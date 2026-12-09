defmodule ThrottlerRebuild.Core.RoutingTable do
  @moduledoc """
  Core-owned routing table: lane name -> the lane's own queue/metrics names.

  Written once at boot from the static fleet definition and only read after
  that. It holds no lane state, only the addresses the HTTP front needs.
  """
  use Agent

  def start_link(providers), do: Agent.start_link(fn -> build(providers) end, name: __MODULE__)

  def entries, do: Agent.get(__MODULE__, & &1)

  def names, do: Agent.get(__MODULE__, &Map.keys/1)

  def resolve(name), do: Agent.get(__MODULE__, &Map.fetch(&1, name))

  defp build(providers) do
    Map.new(providers, fn cfg ->
      {cfg.name,
       %{
         name: cfg.name,
         queue: ThrottlerRebuild.Provider.name(cfg.name, :queue),
         metrics: ThrottlerRebuild.Provider.name(cfg.name, :metrics)
       }}
    end)
  end
end
