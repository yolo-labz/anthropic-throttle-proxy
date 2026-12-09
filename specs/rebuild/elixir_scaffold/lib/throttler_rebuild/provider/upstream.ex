defmodule ThrottlerRebuild.Provider.Upstream do
  @moduledoc """
  This lane's fake upstream. One process per lane, so even a serialized fake
  provider can only slow its own lane. The walled lane answers 429 with the
  TPM headers from the repo's own header list (ratelimit.py:98-124 at base
  c966774) and the `rate_limit_error` envelope shown at ratelimit.py:291.
  """
  use GenServer
  alias ThrottlerRebuild.Provider
  alias ThrottlerRebuild.Provider.Fake

  def start_link(cfg),
    do: GenServer.start_link(__MODULE__, cfg, name: Provider.name(cfg.name, :upstream))

  def call(provider, request),
    do: GenServer.call(Provider.name(provider, :upstream), {:request, request}, 30_000)

  @impl true
  def init(cfg), do: {:ok, cfg}

  @impl true
  def handle_call({:request, request}, _from, cfg) do
    if cfg.response_delay_ms > 0, do: Process.sleep(cfg.response_delay_ms)
    {:reply, respond(cfg, request), cfg}
  end

  defp respond(%{mode: :healthy} = cfg, _request) do
    {200, [{"content-type", "application/json"}], Fake.ok_body(cfg.name)}
  end

  defp respond(%{mode: :rate_limited} = cfg, _request) do
    {429, Fake.tpm_headers(cfg.retry_after_s), Fake.tpm_body()}
  end
end
