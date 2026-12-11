// Thin KasGate HTTP 402 helper: .NET 8, base class library only (HttpClient + System.Text.Json), testnet-10 only.
//
// 1. GET <gateway><endpoint>                      -> 402 + PAYMENT-REQUIRED (Base64 JSON) / JSON challenge body
// 2. retry + X-KasGate-Prepaid: <token>           -> 200 + X-KasGate-Prepaid-Receipt (Base64 JSON with debitId)
// 3. GET /v1/receipts/{txid}   (prepaid:<debitId>) -> signed kasgate-receipt-v1
//
// The token is the whole X-KasGate-Prepaid header value, Base64(JSON{nonce, signature}). Its signature covers a
// single-use per-call debit challenge, so a fresh token is needed for every paid call (the Python SDK in
// packages/buyer-sdk, KasGateClient.prepaid_request, signs it for you). This helper only sends the token: it never
// signs, stores or prints it.

using System.Text.Json;
using System.Text.RegularExpressions;

namespace KasGate402;

/// <summary>Failure with a process exit code: 1 = request/protocol failure, 2 = configuration error.</summary>
public sealed class KasGateException(string message, int exitCode = 1) : Exception(message)
{
    public int ExitCode { get; } = exitCode;
}

/// <summary>A finished HTTP response; header lookups are case-insensitive.</summary>
public sealed record Reply(int Status, IReadOnlyDictionary<string, string> Headers, string Body)
{
    public string Header(string name) => Headers.TryGetValue(name.ToLowerInvariant(), out var v) ? v.Trim() : "";
}

/// <summary>The decoded 402 offer.</summary>
public sealed record Challenge(string Source, string Version, IReadOnlyList<string> Schemes);

public sealed partial class KasGateClient : IDisposable
{
    public const string DefaultGatewayUrl = "https://gw-kasgate.dagvault.io";
    public const string DefaultEndpointPath = "/p/kas-price";
    public const string HeaderPaymentRequired = "PAYMENT-REQUIRED";
    public const string HeaderPrepaid = "X-KasGate-Prepaid";
    public const string HeaderPrepaidReceipt = "X-KasGate-Prepaid-Receipt";
    public const string HeaderResponseHash = "X-KasGate-Response-Hash";
    public const string HeaderEncrypted = "X-KasGate-Encrypted"; // Private 402: exactly "1"
    public const string HeaderRequestTarget = "X-KasGate-Request-Target"; // Private 402: optional routing hint
    public const string ReceiptScheme = "kasgate-receipt-v1";

    // 64-hex on-chain txid, or prepaid:<uuid>: the only ids spliced into /v1/receipts/{txid}.
    [GeneratedRegex("^(?:[0-9a-f]{64}|prepaid:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")]
    private static partial Regex TxidRe();

    [GeneratedRegex(@"^http://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?(/.*)?$")]
    private static partial Regex LocalHttp();

    private readonly string _gatewayUrl;
    private readonly string _endpointPath;
    private readonly string? _prepaidToken; // never printed
    private readonly bool _encrypted;
    private readonly string? _requestTarget;
    private readonly HttpClient _http;

    private KasGateClient(string gatewayUrl, string endpointPath, string? token, bool encrypted, string? target, TimeSpan timeout)
    {
        _gatewayUrl = gatewayUrl;
        _endpointPath = endpointPath;
        _prepaidToken = token;
        _encrypted = encrypted;
        _requestTarget = target;
        // Never follow redirects: a 3xx must not carry the token to another URL. Explicit overall timeout.
        _http = new HttpClient(new HttpClientHandler { AllowAutoRedirect = false }) { Timeout = timeout };
    }

    public string EndpointUrl => _gatewayUrl + _endpointPath;

    public bool HasToken => !string.IsNullOrEmpty(_prepaidToken);

    public override string ToString() => $"KasGateClient[{EndpointUrl}]"; // never include the token

    public void Dispose() => _http.Dispose();

    /// <summary>Reads KASGATE_GATEWAY_URL, KASGATE_ENDPOINT_PATH, KASGATE_PREPAID_TOKEN, KASGATE_ENCRYPTED,
    /// KASGATE_REQUEST_TARGET and KASGATE_TIMEOUT_SECONDS.</summary>
    public static KasGateClient FromEnv()
    {
        static string EnvOr(string name, string fallback) =>
            Environment.GetEnvironmentVariable(name) is { } v && v.Trim().Length > 0 ? v.Trim() : fallback;

        var baseUrl = EnvOr("KASGATE_GATEWAY_URL", DefaultGatewayUrl).TrimEnd('/');
        var path = EnvOr("KASGATE_ENDPOINT_PATH", DefaultEndpointPath);
        if (!path.StartsWith('/')) path = "/" + path;
        // The token rides in a header: never send it over cleartext HTTP to a remote host.
        if (!baseUrl.StartsWith("https://", StringComparison.Ordinal) && !LocalHttp().IsMatch(baseUrl))
            throw new KasGateException("KASGATE_GATEWAY_URL must be https:// (http:// is only allowed for localhost)", 2);
        var target = EnvOr("KASGATE_REQUEST_TARGET", "");
        if (target.Any(char.IsControl))
            throw new KasGateException("KASGATE_REQUEST_TARGET contains control characters", 2);
        if (!double.TryParse(EnvOr("KASGATE_TIMEOUT_SECONDS", "20"), System.Globalization.NumberStyles.Float,
                System.Globalization.CultureInfo.InvariantCulture, out var seconds) || !(seconds > 0))
            throw new KasGateException("KASGATE_TIMEOUT_SECONDS must be a positive number", 2);
        var token = EnvOr("KASGATE_PREPAID_TOKEN", "");
        var flag = EnvOr("KASGATE_ENCRYPTED", "").ToLowerInvariant();
        return new KasGateClient(baseUrl, path, token.Length == 0 ? null : token, flag is "1" or "true" or "yes",
            target.Length == 0 ? null : target, TimeSpan.FromSeconds(seconds));
    }

    /// <summary>GET with an explicit timeout and no redirect following.</summary>
    public async Task<Reply> GetAsync(string url, IReadOnlyDictionary<string, string>? headers = null)
    {
        using var request = new HttpRequestMessage(HttpMethod.Get, url);
        foreach (var (name, value) in headers ?? new Dictionary<string, string>())
            request.Headers.TryAddWithoutValidation(name, value);
        try
        {
            using var response = await _http.SendAsync(request);
            var body = await response.Content.ReadAsStringAsync();
            var lower = new Dictionary<string, string>();
            foreach (var header in response.Headers.Concat(response.Content.Headers))
                lower[header.Key.ToLowerInvariant()] = string.Join(", ", header.Value);
            return new Reply((int)response.StatusCode, lower, body);
        }
        catch (Exception e) when (e is HttpRequestException or TaskCanceledException or IOException)
        {
            throw new KasGateException($"GET {url} failed: {(e is TaskCanceledException ? "timeout" : e.GetType().Name)}");
        }
    }

    /// <summary>Optional Private 402 headers; sent on the 402 probe and on the paid retry.</summary>
    public Dictionary<string, string> Private402Headers()
    {
        var headers = new Dictionary<string, string>();
        if (_encrypted) headers[HeaderEncrypted] = "1";
        if (_requestTarget is not null) headers[HeaderRequestTarget] = _requestTarget;
        return headers;
    }

    /// <summary>Step 1: unpaid call; a payment-gated endpoint answers 402.</summary>
    public Task<Reply> RequestChallengeAsync() => GetAsync(EndpointUrl, Private402Headers());

    /// <summary>The PAYMENT-REQUIRED header is Base64 JSON (raw JSON is tolerated); prepaid-only endpoints send no
    /// header, so fall back to the JSON body.</summary>
    public static Challenge ParseChallenge(Reply reply)
    {
        const string unreadable = "402 response carries no readable PAYMENT-REQUIRED header or JSON challenge";
        var header = reply.Header(HeaderPaymentRequired);
        try
        {
            var json = header.Length == 0 ? reply.Body
                : header.StartsWith('{') ? header
                : System.Text.Encoding.UTF8.GetString(Convert.FromBase64String(header));
            using var doc = JsonDocument.Parse(json);
            var root = doc.RootElement;
            if (root.ValueKind != JsonValueKind.Object) throw new JsonException();
            var entries = root.TryGetProperty("accepts", out var accepts) && accepts.ValueKind == JsonValueKind.Array
                ? accepts.EnumerateArray().ToList()
                : [root];
            var schemes = entries
                .Where(e => e.ValueKind == JsonValueKind.Object && e.TryGetProperty("scheme", out var s) && s.ValueKind == JsonValueKind.String)
                .Select(e => e.GetProperty("scheme").GetString()!)
                .ToList();
            var version = root.TryGetProperty("x402Version", out var v) ? v.ToString() : "?";
            return new Challenge(header.Length == 0 ? "body" : "header", version, schemes);
        }
        catch (Exception e) when (e is JsonException or FormatException)
        {
            throw new KasGateException(unreadable);
        }
    }

    /// <summary>Step 2: retry the same request with the prepaid debit header.</summary>
    public Task<Reply> PayWithPrepaidAsync()
    {
        if (!HasToken) throw new KasGateException("KASGATE_PREPAID_TOKEN is not set", 2);
        var headers = Private402Headers();
        headers[HeaderPrepaid] = _prepaidToken!;
        return GetAsync(EndpointUrl, headers);
    }

    /// <summary>Reject anything but a 64-hex txid or prepaid:&lt;uuid&gt;: the id is spliced into a URL path.</summary>
    public static string ValidateTxid(string? txid) =>
        txid is not null && TxidRe().IsMatch(txid)
            ? txid
            : throw new KasGateException("receipt id from the gateway has an unexpected format; refusing to use it in a URL");

    /// <summary>prepaid:&lt;debitId&gt; from X-KasGate-Prepaid-Receipt.</summary>
    public static string ReceiptTxid(Reply paid)
    {
        var header = paid.Header(HeaderPrepaidReceipt);
        if (header.Length == 0) throw new KasGateException($"paid response has no {HeaderPrepaidReceipt} header");
        string status, debitId;
        try
        {
            using var doc = JsonDocument.Parse(Convert.FromBase64String(header));
            status = doc.RootElement.TryGetProperty("status", out var s) && s.ValueKind == JsonValueKind.String ? s.GetString()! : "";
            debitId = doc.RootElement.TryGetProperty("debitId", out var d) && d.ValueKind == JsonValueKind.String ? d.GetString()! : "";
        }
        catch (Exception e) when (e is JsonException or FormatException or InvalidOperationException)
        {
            throw new KasGateException($"{HeaderPrepaidReceipt} header is malformed");
        }
        if (status != "debited") throw new KasGateException($"prepaid debit status is \"{status}\", expected \"debited\"");
        return ValidateTxid("prepaid:" + debitId);
    }

    public string ReceiptUrl(string txid) => $"{_gatewayUrl}/v1/receipts/{Uri.EscapeDataString(ValidateTxid(txid))}";

    /// <summary>Step 3: GET /v1/receipts/{txid} and run the checks that need no key material: scheme, txid and, when
    /// the paid response carried X-KasGate-Response-Hash, the response hash. gateway_signature is NOT verified here;
    /// use verify_receipt from packages/buyer-sdk (or verifyReceipt from packages/js-client) for that.</summary>
    public async Task<(JsonElement Receipt, string Url)> FetchReceiptAsync(string txid, Reply paid)
    {
        var url = ReceiptUrl(txid);
        var reply = await GetAsync(url);
        if (reply.Status != 200) throw new KasGateException($"GET {url} -> {reply.Status} (receipt not available)");
        JsonElement receipt;
        try
        {
            receipt = JsonDocument.Parse(reply.Body).RootElement.Clone();
        }
        catch (JsonException)
        {
            throw new KasGateException("receipt response is not JSON");
        }
        string? Field(string name) => receipt.ValueKind == JsonValueKind.Object && receipt.TryGetProperty(name, out var v) && v.ValueKind == JsonValueKind.String ? v.GetString() : null;
        if (Field("scheme") != ReceiptScheme) throw new KasGateException($"receipt scheme is not {ReceiptScheme}");
        if (Field("txid") != txid) throw new KasGateException("receipt txid does not match the requested txid");
        var expected = paid.Header(HeaderResponseHash).ToLowerInvariant();
        if (expected.Length > 0 && Field("response_sha256") != expected)
            throw new KasGateException("receipt response_sha256 does not match X-KasGate-Response-Hash");
        return (receipt, url);
    }
}
