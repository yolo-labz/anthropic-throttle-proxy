defmodule ThrottlerRebuild.Provider.Config do
  @moduledoc """
  This lane's configuration, in its own process. `public/1` drops the API
  key so the lane-scoped health route can expose the rest.
  """
  use GenServer
  alias ThrottlerRebuild.Provider

  def start_link(cfg),
    do: GenServer.start_link(__MODULE__, cfg, name: Provider.name(cfg.name, :config))

  def fetch(provider, key), do: GenServer.call(Provider.name(provider, :config), {:fetch, key})

  def public(provider) do
    {:ok, cfg} = fetch(provider, :__all__)
    Map.drop(cfg, [:api_key, :__all__])
  end

  @impl true
  def init(cfg), do: {:ok, cfg}

  @impl true
  def handle_call({:fetch, :__all__}, _from, cfg), do: {:reply, {:ok, cfg}, cfg}

  def handle_call({:fetch, key}, _from, cfg), do: {:reply, Map.fetch(cfg, key), cfg}
end
