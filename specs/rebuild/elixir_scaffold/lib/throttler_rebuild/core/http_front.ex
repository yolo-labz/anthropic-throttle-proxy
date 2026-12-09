defmodule ThrottlerRebuild.Core.HttpFront do
  @moduledoc """
  Core-owned HTTP front: accepts connections, parses a request head, and
  hands the request to exactly one lane's `Lane.request/2`.

  Isolation properties:
    * one acceptor process, one handler process per connection; a handler
      blocked inside a lane's queue holds only its own socket;
    * the front owns no lane state and makes no retry/limit decision;
    * an unknown lane is a 404 and never a dispatch guess.

  Plain `:gen_tcp` on purpose: no dependency, runs offline.
  """
  use GenServer
  require Logger

  @head_limit 16_384
  @head_deadline_ms 5_000

  def start_link(opts), do: GenServer.start_link(__MODULE__, opts, name: __MODULE__)

  def port, do: GenServer.call(__MODULE__, :port)

  @impl true
  def init(opts) do
    port = Keyword.get(opts, :port, 0)

    {:ok, lsock} =
      :gen_tcp.listen(port, [
        :binary,
        packet: :raw,
        active: false,
        reuseaddr: true,
        backlog: 128
      ])

    {:ok, actual} = :inet.port(lsock)
    Logger.info("http front listening on http://127.0.0.1:#{actual}")

    acceptor = spawn_link(fn -> accept_loop(lsock) end)
    {:ok, %{lsock: lsock, port: actual, acceptor: acceptor}}
  end

  @impl true
  def handle_call(:port, _from, state), do: {:reply, state.port, state}

  @impl true
  def handle_info({:EXIT, pid, reason}, %{acceptor: pid} = state) do
    {:stop, {:acceptor_exited, reason}, state}
  end

  def handle_info(_msg, state), do: {:noreply, state}

  # -- accept loop -----------------------------------------------------------

  defp accept_loop(lsock) do
    case :gen_tcp.accept(lsock) do
      {:ok, sock} ->
        pid =
          spawn(fn ->
            receive do
              :go -> handle_conn(sock)
            end
          end)

        :ok = :gen_tcp.controlling_process(sock, pid)
        send(pid, :go)
        accept_loop(lsock)

      {:error, :closed} ->
        :ok

      {:error, _reason} ->
        Process.sleep(50)
        accept_loop(lsock)
    end
  end

  # -- one connection --------------------------------------------------------

  defp handle_conn(sock) do
    deadline = System.monotonic_time(:millisecond) + @head_deadline_ms

    result =
      with {:ok, head, rest} <- read_head(sock, "", deadline),
           {:ok, method, path, headers} <- parse_head(head),
           {:ok, body} <- read_body(sock, rest, header_int(headers, "content-length", 0)) do
        {:ok, method, path, headers, body}
      end

    case result do
      {:ok, method, path, _headers, body} ->
        {status, resp_headers, resp_body} = dispatch(method, strip_query(path), body)
        send_response(sock, status, resp_headers, resp_body)

      {:error, :too_large} ->
        send_response(sock, 431, [], "request head too large")

      {:error, _} ->
        send_response(sock, 400, [], "bad request")
    end
  rescue
    _ -> send_response(sock, 500, [], "internal error")
  after
    :gen_tcp.close(sock)
  end

  defp read_head(sock, acc, deadline) do
    case :binary.match(acc, "\r\n\r\n") do
      {pos, 4} ->
        {:ok, binary_part(acc, 0, pos + 4), binary_part(acc, pos + 4, byte_size(acc) - pos - 4)}

      :nomatch ->
        cond do
          byte_size(acc) > @head_limit ->
            {:error, :too_large}

          System.monotonic_time(:millisecond) >= deadline ->
            {:error, :timeout}

          true ->
            case :gen_tcp.recv(sock, 0, @head_deadline_ms) do
              {:ok, data} -> read_head(sock, acc <> data, deadline)
              {:error, reason} -> {:error, reason}
            end
        end
    end
  end

  defp parse_head(head) do
    case String.split(head, "\r\n", parts: 2) do
      [request_line, rest] ->
        case String.split(request_line, " ") do
          [method, path, _version] ->
            headers =
              rest
              |> String.split("\r\n")
              |> Enum.reject(&(&1 == ""))
              |> Enum.flat_map(&parse_header/1)

            {:ok, method_atom(method), path, headers}

          _ ->
            {:error, :bad_request_line}
        end

      _ ->
        {:error, :bad_head}
    end
  end

  defp parse_header(line) do
    case String.split(line, ":", parts: 2) do
      [key, value] -> [{String.downcase(String.trim(key)), String.trim(value)}]
      _ -> []
    end
  end

  defp method_atom("GET"), do: :get
  defp method_atom("POST"), do: :post
  defp method_atom(_), do: :other

  defp read_body(_sock, initial, 0), do: {:ok, initial}

  defp read_body(_sock, initial, length) when byte_size(initial) >= length do
    {:ok, binary_part(initial, 0, length)}
  end

  defp read_body(sock, initial, length) do
    case :gen_tcp.recv(sock, length - byte_size(initial), 2_000) do
      {:ok, more} -> read_body(sock, initial <> more, length)
      {:error, reason} -> {:error, reason}
    end
  end

  defp header_int(headers, key, default) do
    case List.keyfind(headers, key, 0) do
      {^key, value} ->
        case Integer.parse(value) do
          {n, _} when n >= 0 -> n
          _ -> default
        end

      nil ->
        default
    end
  end

  defp strip_query(path), do: path |> String.split("?") |> hd()

  # -- routes: the front owns routing only ----------------------------------

  defp dispatch(:get, "/", _body) do
    {200, [{"content-type", "text/plain"}],
     "throttler_rebuild scaffold\nroutes:\n  GET  /health\n  GET  /v1/:provider/health\n  POST /v1/:provider/messages\n"}
  end

  defp dispatch(:get, "/health", _body), do: json(200, ThrottlerRebuild.Core.Health.snapshot())

  defp dispatch(:post, path, body) do
    case String.split(path, "/") do
      ["", "v1", provider, "messages"] -> lane(provider, body)
      _ -> not_found()
    end
  end

  defp dispatch(:get, path, _body) do
    case String.split(path, "/") do
      ["", "v1", provider, "health"] -> lane_health(provider)
      _ -> not_found()
    end
  end

  defp dispatch(_method, _path, _body), do: not_found()

  defp lane_health(provider_segment) do
    case find_provider(provider_segment) do
      nil ->
        not_found()

      name ->
        json(200, %{
          provider: name,
          config: ThrottlerRebuild.Provider.Config.public(name),
          metrics: ThrottlerRebuild.Provider.Metrics.snapshot(name)
        })
    end
  end

  defp lane(provider_segment, body) do
    case find_provider(provider_segment) do
      nil ->
        not_found()

      name ->
        case ThrottlerRebuild.Provider.Lane.request(name, %{body: body}) do
          {:ok, status, headers, resp_body} -> {status, headers, resp_body}
          {:error, :lane_restarting} -> {503, [{"retry-after", "1"}], "lane restarting"}
          {:error, _reason} -> {503, [{"retry-after", "1"}], "lane unavailable"}
        end
    end
  end

  defp find_provider(segment) do
    Enum.find_value(ThrottlerRebuild.Core.RoutingTable.entries(), fn {name, _entry} ->
      if Atom.to_string(name) == segment, do: name
    end)
  end

  defp not_found, do: {404, [{"content-type", "text/plain"}], "not found"}

  defp json(status, payload) do
    {status, [{"content-type", "application/json"}], JSON.encode!(payload)}
  end

  # -- response --------------------------------------------------------------

  defp send_response(sock, status, headers, body) do
    headers =
      if List.keymember?(headers, "content-type", 0) do
        headers
      else
        [{"content-type", "application/json"} | headers]
      end

    headers =
      headers ++
        [
          {"content-length", Integer.to_string(byte_size(body))},
          {"connection", "close"}
        ]

    response =
      "HTTP/1.1 #{status} #{reason(status)}\r\n" <>
        Enum.map_join(headers, "", fn {k, v} -> "#{k}: #{v}\r\n" end) <>
        "\r\n" <> body

    :gen_tcp.send(sock, response)
  end

  defp reason(200), do: "OK"
  defp reason(400), do: "Bad Request"
  defp reason(401), do: "Unauthorized"
  defp reason(404), do: "Not Found"
  defp reason(429), do: "Too Many Requests"
  defp reason(431), do: "Request Header Fields Too Large"
  defp reason(500), do: "Internal Server Error"
  defp reason(503), do: "Service Unavailable"
  defp reason(_), do: "Status"
end
