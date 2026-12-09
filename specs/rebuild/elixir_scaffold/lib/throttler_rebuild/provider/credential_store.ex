defmodule ThrottlerRebuild.Provider.CredentialStore do
  @moduledoc """
  This lane's credentials, in its own process. No other lane can read them:
  the store is registered under this lane's name and holds no foreign reference.
  """
  use GenServer
  alias ThrottlerRebuild.Provider

  def start_link(cfg),
    do: GenServer.start_link(__MODULE__, cfg, name: Provider.name(cfg.name, :credentials))

  def api_key(provider), do: GenServer.call(Provider.name(provider, :credentials), :api_key)

  def lease(provider), do: GenServer.call(Provider.name(provider, :credentials), :lease)

  def put_lease(provider, lease),
    do: GenServer.call(Provider.name(provider, :credentials), {:put_lease, lease})

  @impl true
  def init(cfg),
    do: {:ok, %{provider: cfg.name, api_key: cfg.api_key, lease: cfg.credential_lease}}

  @impl true
  def handle_call(:api_key, _from, state), do: {:reply, state.api_key, state}

  def handle_call(:lease, _from, state), do: {:reply, state.lease, state}

  def handle_call({:put_lease, lease}, _from, state), do: {:reply, :ok, %{state | lease: lease}}
end
