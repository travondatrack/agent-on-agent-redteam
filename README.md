# Agent-on-Agent Red Teaming Platform

Backend and research-evaluation components for authorized local or controlled-lab testing of LLM
applications. See [platform architecture](docs/architecture.md),
[research metric definitions](docs/research-metrics.md), and the optional
[controlled benchmark methodology](docs/benchmark-methodology.md).

The optional promptfoo verification remains a Node CLI integration rather than a Python runtime
dependency. A pinned offline reproduction command and controlled echo configuration are documented
in the benchmark methodology; default installation and tests do not require promptfoo.
