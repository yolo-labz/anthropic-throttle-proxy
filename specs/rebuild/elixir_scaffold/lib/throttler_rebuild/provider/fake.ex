defmodule ThrottlerRebuild.Provider.Fake do
  @moduledoc """
  Response shapes for the two fake lanes.

  Header names are the repo's own keys (src/anthropic_throttle_proxy/ratelimit.py:98
  at base c966774); the 429 envelope is the one quoted at ratelimit.py:291:

      429 {"type":"error","error":{"type":"rate_limit_error","message":"Error"}}

  The message text "TPM limit" is scaffold wording, not a vendor string: the
  repo carries no literal TPM body. The TPM signal here is the header pair
  `retry-after` + `anthropic-ratelimit-tokens-remaining: 0`.
  """

  def tpm_headers(retry_after_s) do
    [
      {"retry-after", Integer.to_string(retry_after_s)},
      {"anthropic-ratelimit-tokens-remaining", "0"},
      {"content-type", "application/json"}
    ]
  end

  def tpm_body do
    ~s({"type":"error","error":{"type":"rate_limit_error","message":"TPM limit"}})
  end

  def ok_body(provider) do
    JSON.encode!(%{lane: to_string(provider), ok: true})
  end
end
