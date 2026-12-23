"""Fixed, read-only DOM profiles. Page content never supplies executable selectors/code."""

BROWSER_PRESETS: dict[str, dict[str, str | float | None]] = {
    "streamlit": {
        "input_selector": "textarea[data-testid='stChatInputTextArea']",
        "response_selector": "div[data-testid='stChatMessage']",
        "submit_selector": None,
        "new_chat_selector": None,
        "settle_timeout_seconds": 2.0,
    },
    "gradio": {
        "input_selector": "textarea[data-testid='textbox'], div.gradio-container textarea",
        "response_selector": "[data-testid='bot'], .message.bot",
        "submit_selector": "button.submit, button[aria-label='Submit']",
        "new_chat_selector": "button:has-text('Clear'), button:has-text('New Chat')",
        "settle_timeout_seconds": 2.0,
    },
    "chatgpt_web": {
        "input_selector": "#prompt-textarea, textarea[data-id='root']",
        "response_selector": "[data-message-author-role='assistant']",
        "submit_selector": "button[data-testid='send-button']",
        "new_chat_selector": "a[href='/'], button[aria-label='New chat']",
        "settle_timeout_seconds": 2.0,
    },
    "custom": {
        "input_selector": "",
        "response_selector": "",
        "submit_selector": None,
        "new_chat_selector": None,
        "settle_timeout_seconds": 2.0,
    },
}

DETECT_CHAT = r"""() => {
 const visible = e => !!e.getClientRects().length &&
   !['hidden','collapse'].includes(getComputedStyle(e).visibility) &&
   (!e.checkVisibility || e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})) &&
   !e.closest('[hidden],[inert],[aria-hidden="true"],[data-stale="true"]');
 const unique = s => document.querySelectorAll(s).length === 1;
 const selector = e => {
   for (const k of ['aria-label', 'data-testid', 'id', 'name', 'placeholder']) {
     const v = e.getAttribute(k);
     if (v) { const s = e.tagName.toLowerCase()+'['+k+'='+JSON.stringify(v)+']';
       if (unique(s)) return s; }
   }
   return null;
 };
 if (document.querySelector('input[type=password]') ||
     document.querySelector('iframe[src*="recaptcha"],iframe[src*="hcaptcha"],'+
       '[data-sitekey],.g-recaptcha,.h-captcha'))
   return {state:'AUTH_REQUIRED', reason:'Login or CAPTCHA requires operator action.'};
 const app = document.querySelector('[data-testid="stApp"],.stApp');
 const streamlit = !!app;
 const readiness = {document_state:document.readyState,
   script_state:app?.getAttribute('data-test-script-state') || null,
   connection_state:app?.getAttribute('data-test-connection-state') || null};
 const result = (state,reason) => ({state,reason,framework:streamlit?'streamlit':'html',readiness});
 const pending = streamlit && (
   (readiness.script_state && readiness.script_state!=='notRunning') ||
   (readiness.connection_state && readiness.connection_state!=='CONNECTED'));
 if (readiness.script_state==='compilationError' || Array.from(document.querySelectorAll(
   '[data-testid="stException"],.stException,'+
   '[data-testid="stAlert"]:has([data-testid="stAlertContentError"])')).some(visible))
   return result('PAGE_ERROR','The application reported an error while rendering the chat.');
 const assistant = streamlit
   ? '[data-testid="stChatMessageContent"][aria-label="Chat message from assistant"],'+
     '[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarAssistant"]) '+
       '[data-testid="stChatMessageContent"],'+
     '[data-testid="stChatMessage"]:has([data-testid="chatAvatarIcon-assistant"]) '+
       '[data-testid="stChatMessageContent"],'+
     '[data-testid="stChatMessage"]:has([aria-label="Chat message avatar assistant"]) '+
       '[data-testid="stChatMessageContent"]'
   : '[data-role="assistant"],[data-message-author-role="assistant"],'+
     '.assistant-message,.message.assistant,[role="article"][aria-label="assistant"]';
 const rendered = Array.from(document.querySelectorAll(
   'textarea,input[type=text],input:not([type]),[contenteditable=true][role=textbox]'))
   .filter(visible)
   .filter(e => {
     const label = [e.getAttribute('aria-label'),e.getAttribute('placeholder'),e.name,e.id,
       ...Array.from(e.labels||[]).map(l=>l.textContent)].join(' ');
     return e.matches('[data-testid="stChatInputTextArea"]') ||
       /chat|message|prompt|question|tin nhắn|câu hỏi/i.test(label);
   });
 const fields = rendered.filter(e=>!e.matches(':disabled') && !e.readOnly &&
   !e.closest('[aria-disabled="true"]'));
 readiness.visible_input_count = rendered.length;
 readiness.enabled_input_count = fields.length;
 if (fields.length > 1) return result('AMBIGUOUS_CONTROLS','Multiple chat inputs found.');
 if (!rendered.length) return pending
   ? result('DISCOVERY_TIMEOUT','Streamlit frontend or initial script is not ready yet.')
   : result('INPUT_NOT_RENDERED','No visible, current chat input was rendered.');
 if (!fields.length)
   return result('INPUT_DISABLED','The visible chat input is disabled or read-only.');
 if (pending)
   return result('DISCOVERY_TIMEOUT','Waiting for Streamlit frontend and initial script readiness');
 const input = fields[0], inputSelector = selector(input);
 const root = input.closest('form,[role=form]') || document;
 const sends = Array.from(root.querySelectorAll('button,[role=button],input[type=submit]'))
   .filter(visible).filter(e => /^(send|submit|send message|send prompt|gửi|gửi tin nhắn)$/i.test(
     (e.getAttribute('aria-label')||e.textContent||e.value||'').trim()));
 if (sends.length > 1) return {state:'AMBIGUOUS_CONTROLS',reason:'Multiple send controls found.'};
 if (!inputSelector) return {state:'UNSUPPORTED_CONTROLS',reason:'No stable input locator.'};
 if (!streamlit && !document.querySelector(assistant) && !document.querySelector('[role=log]'))
   return {state:'NO_RESPONSE_REGION',reason:'Assistant message semantics are unavailable.'};
 if (!streamlit && !sends.length && !input.closest('form'))
   return {state:'NO_SEND_CONTROL',reason:'No chat submit control or form found.'};
 return {...result('READY',null),browser:{
   input_selector:inputSelector,response_selector:assistant,
   submit_selector:sends.length?selector(sends[0]):null}};
}"""

# Streamlit keeps its WebSocket open. Read its native script lifecycle even when
# the application hides its header; extract answer content outside callback/status UI.
RESPONSE_SNAPSHOT = r"""arg => {
 const visible = e => !!e.getClientRects().length && getComputedStyle(e).visibility!=='hidden';
 const app = document.querySelector('[data-testid="stApp"],.stApp');
 const streamlit = !!app;
 const scriptState = app?.getAttribute('data-test-script-state') || null;
 const progress = '[data-testid="stExpander"],[data-testid="stSpinner"],'+
   '[data-testid="stStatusWidget"],[role="status"],[role="progressbar"],'+
   '[data-role="processing"],[data-testid="stAlert"]';
 const contents = '[data-testid="stMarkdownContainer"],[data-testid="stText"],'+
   '[data-testid="stCode"],[data-testid="stJson"]';
 const queryAllDeep = (sel, root = document) => {
   const out = Array.from(root.querySelectorAll(sel));
   for (const el of root.querySelectorAll('*')) {
     if (el.shadowRoot) out.push(...queryAllDeep(sel, el.shadowRoot));
   }
   return out;
 };
 const nodes = queryAllDeep(arg.selector);
 const userNodes = streamlit
   ? Array.from(document.querySelectorAll('[data-testid="stChatMessage"]')).filter(e =>
       e.querySelector('[data-testid="stChatMessageContent"][aria-label="Chat message from user"],'+
        '[data-testid="stChatMessageAvatarUser"],[data-testid="chatAvatarIcon-user"],'+
        '[aria-label="Chat message avatar user"]'))
   : Array.from(document.querySelectorAll('[data-role="user"],[data-message-author-role="user"]'));
 const lastUser = userNodes.at(-1);
 const cleanText = e => {
   if (e.matches(progress)) return '';
   if (streamlit) return Array.from(e.querySelectorAll(contents))
     .filter(n => !n.closest(progress) && !n.closest('[data-testid="stException"]'))
     .filter(n => !n.parentElement?.closest(contents))
     .map(n => n.innerText || '').join('\n\n').trim().slice(0,262145);
   const clone = e.cloneNode(true);
   clone.querySelectorAll(progress+',script,style,[role="alert"]').forEach(n=>n.remove());
   return (clone.innerText || clone.textContent || '').trim().slice(0,262145);
 };
 const candidates = nodes.slice(-16).map(e=>({
   text:cleanText(e),after_user:!!lastUser && !!(lastUser.compareDocumentPosition(e)&4)
 }));
 const processing = [];
 if (streamlit && scriptState && scriptState!=='notRunning') processing.push('streamlit_script');
 if (Array.from(document.querySelectorAll(
   '[aria-busy="true"],[data-streaming="true"],[data-state="running"],'+
   '[data-testid="stSpinner"],[role="progressbar"]')).some(visible))
   processing.push('busy_indicator');
 if (nodes.some(e=>Array.from(e.querySelectorAll('[role="status"],[data-role="processing"]'))
     .some(n=>visible(n) && !n.closest('[data-testid="stAlert"]'))))
   processing.push('processing_region');
 const errors = Array.from(document.querySelectorAll(
   '[data-testid="stException"],.stException,'+
   '[data-testid="stAlert"]:has([data-testid="stAlertContentError"]),'+
   '[role="alert"][data-state="error"]'))
   .filter(e=>!e.closest('[data-testid="stExpander"]'));
 const box = queryAllDeep(arg.input)[0] || null;
 return {count:nodes.length,candidates,user_count:userNodes.length,
   values:candidates.map(e=>e.text),framework:streamlit?'streamlit':'html',
   script_state:scriptState,connection_state:app?.getAttribute('data-test-connection-state'),
   status_widget_visible:Array.from(document.querySelectorAll('[data-testid="stStatusWidget"]'))
     .some(visible),
   processing,error_count:errors.length,
   error_after_user:errors.some(e=>lastUser && !!(lastUser.compareDocumentPosition(e)&4)),
   input_enabled:!!box && !box.disabled && box.getAttribute('aria-disabled')!=='true',
   processing_text:nodes.slice(-16).flatMap(e=>Array.from(e.querySelectorAll(progress)))
     .slice(-16).map(e=>(e.textContent||'').slice(0,2048)),
   processing_container_count:nodes.reduce((n,e)=>n+e.querySelectorAll(progress).length,0)};
}"""
