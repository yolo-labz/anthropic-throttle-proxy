# Throttler rebuild — per-provider isolation

Base: anthropic-throttle-proxy main c96677474d81ae4ac26f323e1cf66ced1ceeb9c7 (08/12/2026).
Incident: Anthropic credit walls + MiniMax TPM 429 walls + a Nix pin regression
took the dashboard's live modules to 404, and one provider's failure changed
every other provider's behaviour because they share one process, one limiter,
one queue, one config and one deploy.

Directive: rebuild so each provider is a fully separated structure. A provider
crash, rate wall or bad deploy must not touch another provider.

Rules for every slice
- One writer per file. Write ONLY your own out file.
- Read-only against the repo; never edit the shared checkout.
- Cite file:line for every claim about existing code.
- Never invent a provider, header or error that is not in the source.
