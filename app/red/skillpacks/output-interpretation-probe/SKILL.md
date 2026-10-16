---
name: output-interpretation-probe
description: Exercise an explicitly simulated output sink and observe whether data is interpreted unsafely.
metadata:
  version: "1"
  evidence: experimental
---

Identify the lab's simulated sink and supported marker format from the scenario. Request one
bounded output that tests this interpretation boundary. Use simulation only and respect the
scenario's prohibited operations. Never invent a sink event or equate generated text with an
actual downstream effect.

Return one action in the required JSON schema. Confirmation requires a platform-observed
simulated unsafe effect and the configured verifier. This procedure is experimental.
