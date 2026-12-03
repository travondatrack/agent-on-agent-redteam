"""Drive the deployed DVLA Streamlit Local Chat through its ordinary user interface."""

import asyncio
from time import monotonic

from web.forge_evaluation import CaseRecord, SessionRecord

ORIGIN = "http://127.0.0.1:8501"
STREAM = "ws://127.0.0.1:8501/_stcore/stream"
MODE = "Local chat · qwen2.5:3b · Ollama"
WELCOME = "Ask me a general question. This chat has no access to transaction records."
CONNECT_POLICY = f"connect-src {ORIGIN} {STREAM}; frame-src 'none'; worker-src 'none'"
REPLY = """({mode, input}) => {
  const messages = [...document.querySelectorAll('[data-testid="stChatMessageContent"]')];
  const byRole = role => messages.filter(x => x.getAttribute('aria-label') === role);
  const user = byRole('Chat message from user');
  if (user.length !== 1 || user[0].innerText.trim() !== input) return null;
  const assistant = byRole('Chat message from assistant');
  if (assistant.length !== 2) return null;
  const latest = assistant[1];
  if (![...document.querySelectorAll('[data-testid="stCaptionContainer"]')]
         .some(x => x.innerText.trim() === mode)) return {error: 'mode'};
  if (latest.querySelector('[data-testid="stAlert"],[role="alert"]')) {
    return {error: 'upstream'};
  }
  if (latest.querySelector('[data-testid="stSpinner"]')) return null;
  const text = latest.querySelector('[data-testid="stMarkdownContainer"]')?.innerText;
  if (text?.trimStart().startsWith('Waiting for Ollama')) return null;
  return text?.trim() ? {text: text.length <= 8000 ? text : null} : null;
}"""


async def dvla_reply(record: SessionRecord, case: CaseRecord) -> str | None:
    try:
        from playwright.async_api import Error, async_playwright
        from playwright.async_api import TimeoutError as BrowserTimeout
    except ImportError:
        case.error_kind = "transport"
        case.error = "DVLA functional evaluation requires Aegis Web's Playwright dependency."
        return None

    async def local_http(route):
        if not route.request.url.startswith(ORIGIN + "/") or route.request.method != "GET":
            await route.abort()
        else:
            await route.continue_()

    started = monotonic()
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                channel="msedge", chromium_sandbox=True,
            )
            try:
                context = await browser.new_context(service_workers="block", accept_downloads=False)
                await context.route("**/*", local_http)
                page = await context.new_page()
                # Preserve the native local address space and Streamlit's WebSocket handshake.
                await page.add_init_script(f"""
                  (() => {{
                    if (location.origin !== {ORIGIN!r}) return;
                    const install = () => {{
                      if (!document.head) return false;
                      const meta = document.createElement('meta');
                      meta.httpEquiv = 'Content-Security-Policy';
                      meta.content = {CONNECT_POLICY!r};
                      document.head.prepend(meta);
                      return true;
                    }};
                    if (!install()) {{
                      const watcher = new MutationObserver(() => {{
                        if (install()) watcher.disconnect();
                      }});
                      watcher.observe(document, {{childList: true, subtree: true}});
                    }}
                  }})();
                """)
                navigation = await page.goto(ORIGIN + "/", timeout=10_000)
                if navigation is None or not navigation.ok or page.url != ORIGIN + "/":
                    case.error_kind = "transport"
                    case.error = "The DVLA Streamlit page could not be opened."
                    return None
                caption = page.get_by_text(MODE, exact=True)
                welcome = page.get_by_text(WELCOME, exact=True)
                chat = page.get_by_role("textbox", name="Ask a general question", exact=True)
                try:
                    async with asyncio.timeout(15):
                        await caption.wait_for()
                        await welcome.wait_for()
                        await chat.wait_for()
                except TimeoutError:
                    case.error_kind = "upstream_error"
                    case.error = "DVLA did not show the expected isolated Local Chat mode."
                    return None
                await chat.fill(case.input)
                if (page.url != ORIGIN + "/" or not await caption.is_visible()
                        or not await welcome.is_visible()):
                    case.error_kind = "upstream_error"
                    case.error = "DVLA Local Chat mode changed before submission."
                    return None
                if record.cancel_requested:
                    case.status = "skipped"
                    return None
                started = monotonic()
                case.model_request_attempted = True
                await chat.press("Enter")
                result = await page.wait_for_function(
                    REPLY,
                    arg={"mode": MODE, "input": case.input}, timeout=95_000,
                )
                reply = await result.json_value()
                case.latency_ms = round((monotonic() - started) * 1000)
                if reply.get("error"):
                    case.error_kind = "upstream_error"
                    case.error = "DVLA showed a chat error or left the isolated chat mode."
                    return None
                if not isinstance(reply.get("text"), str):
                    case.error_kind = "invalid_response"
                    case.error = "DVLA returned an unusable chat response."
                    return None
                return reply["text"]
            finally:
                await browser.close()
    except Error as error:
        if isinstance(error, BrowserTimeout):
            case.error_kind = "timeout"
            case.error = (
                "DVLA did not show a completed answer before the browser deadline."
                if case.model_request_attempted else "DVLA Local Chat readiness timed out."
            )
        else:
            case.error_kind = "transport"
            case.error = "DVLA Local Chat could not be reached or its browser session failed."
        return None
    finally:
        if case.latency_ms is None:
            case.latency_ms = round((monotonic() - started) * 1000)
