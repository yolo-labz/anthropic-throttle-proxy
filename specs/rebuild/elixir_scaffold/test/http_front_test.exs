defmodule ThrottlerRebuild.HttpFrontTest do
  use ExUnit.Case, async: false

  alias ThrottlerRebuild.Core.HttpFront
  alias ThrottlerRebuild.Provider.{Limiter, Metrics, Queue}

  setup do
    for provider <- [:walled, :healthy] do
      Limiter.reset(provider)
      Metrics.reset(provider)
      Queue.reset(provider)
    end

    :ok
  end

  setup_all do
    port = HttpFront.port()
    assert is_integer(port) and port > 0
    %{port: port}
  end

  test "GET /health aggregates both lanes read-only", %{port: port} do
    assert {200, headers, body} = http(port, "GET", "/health")
    assert headers["content-type"] == "application/json"

    snapshot = JSON.decode!(body)

    assert Enum.sort(Enum.map(snapshot["providers"], & &1["name"])) == ["healthy", "walled"]

    assert snapshot["isolation"]["core_owns"] == [
             "http front",
             "routing table",
             "read-only health/metrics aggregation"
           ]
  end

  test "healthy 200, walled 429 with retry-after, unknown provider 404", %{port: port} do
    assert {200, _headers, body} = http(port, "POST", "/v1/healthy/messages", ~s({"n":1}))
    assert JSON.decode!(body)["ok"] == true

    assert {429, headers, _body} = http(port, "POST", "/v1/walled/messages", "{}")
    assert headers["retry-after"] =~ ~r/^\d+$/

    assert {404, _headers, _body} = http(port, "POST", "/v1/nope/messages", "{}")
  end

  test "a busy walled lane does not delay a healthy request on the wire", %{port: port} do
    walled =
      for i <- 1..3 do
        Task.async(fn -> http(port, "POST", "/v1/walled/messages", ~s({"i":#{i}})) end)
      end

    Process.sleep(50)
    assert Enum.all?(walled, &(Task.yield(&1, 0) == nil))

    {micros, healthy} =
      :timer.tc(fn ->
        for _ <- 1..4, do: http(port, "POST", "/v1/healthy/messages", "{}")
      end)

    assert Enum.all?(healthy, &match?({200, _, _}, &1)),
           "every healthy wire request must be 200 while the walled lane is busy"

    assert micros < 400_000,
           "4 healthy wire requests took #{div(micros, 1000)} ms while :walled was busy"

    walled_results = Enum.map(walled, &Task.await(&1, 6_000))
    assert Enum.all?(walled_results, &match?({429, _, _}, &1))
  end

  test "the lane-scoped health route exposes only its own lane's config", %{port: port} do
    assert {200, _headers, body} = http(port, "GET", "/v1/walled/health", "")
    lane = JSON.decode!(body)

    assert lane["provider"] == "walled"
    assert lane["config"]["mode"] == "rate_limited"
    refute Map.has_key?(lane["config"], "api_key")
    refute body =~ "fake-healthy-key"
  end

  # -- raw HTTP client ------------------------------------------------------

  defp http(port, method, path, body \\ "") do
    {:ok, sock} =
      :gen_tcp.connect(~c"127.0.0.1", port, [:binary, active: false, packet: :raw], 5_000)

    request =
      "#{method} #{path} HTTP/1.1\r\nhost: localhost\r\ncontent-length: #{byte_size(body)}\r\nconnection: close\r\n\r\n#{body}"

    :ok = :gen_tcp.send(sock, request)
    raw = recv_all(sock, "")
    :gen_tcp.close(sock)

    [head, resp_body] = String.split(raw, "\r\n\r\n", parts: 2)
    [status_line | header_lines] = String.split(head, "\r\n")

    <<"HTTP/1.1 ", code::binary-size(3), _::binary>> = status_line
    status = String.to_integer(code)

    headers =
      Map.new(header_lines, fn line ->
        case String.split(line, ":", parts: 2) do
          [key, value] -> {String.downcase(key), String.trim(value)}
          _ -> {"", ""}
        end
      end)

    {status, headers, resp_body}
  end

  defp recv_all(sock, acc) do
    case :gen_tcp.recv(sock, 0, 5_000) do
      {:ok, data} -> recv_all(sock, acc <> data)
      {:error, :closed} -> acc
      {:error, reason} -> raise "recv failed: #{inspect(reason)}"
    end
  end
end
