// 3-step KasGate HTTP 402 flow on .NET 8 with no NuGet packages:
//
//     KASGATE_PREPAID_TOKEN='<X-KasGate-Prepaid value>' dotnet run
//
// Optional: KASGATE_GATEWAY_URL, KASGATE_ENDPOINT_PATH, KASGATE_ENCRYPTED=1, KASGATE_REQUEST_TARGET,
// KASGATE_TIMEOUT_SECONDS. Exit codes: 0 ok, 1 request/protocol failure, 2 configuration error (including a missing
// KASGATE_PREPAID_TOKEN).
using KasGate402;

try
{
    using var client = KasGateClient.FromEnv();
    var url = client.EndpointUrl;

    // Step 1: unpaid call -> 402 + PAYMENT-REQUIRED
    var first = await client.RequestChallengeAsync();
    Console.WriteLine($"[1/3] GET {url} -> {first.Status}");
    if (first.Status != 402) throw new KasGateException($"expected 402 Payment Required, got HTTP {first.Status}");
    var challenge = KasGateClient.ParseChallenge(first);
    Console.WriteLine($"      PAYMENT-REQUIRED ({challenge.Source}): x402Version={challenge.Version} schemes={string.Join(",", challenge.Schemes)}");
    if (!client.HasToken)
        throw new KasGateException("set KASGATE_PREPAID_TOKEN (a signed X-KasGate-Prepaid value) to run steps 2-3", 2);

    // Step 2: retry with X-KasGate-Prepaid (+ optional Private 402 headers)
    var paid = await client.PayWithPrepaidAsync();
    Console.WriteLine($"[2/3] GET {url} + X-KasGate-Prepaid -> {paid.Status}");
    if (paid.Status is < 200 or > 299) throw new KasGateException($"paid retry failed with HTTP {paid.Status}");
    var body = paid.Body.Trim();
    Console.WriteLine($"      body: {(body.Length > 200 ? body[..200] : body)}");
    var txid = KasGateClient.ReceiptTxid(paid);
    Console.WriteLine($"      txid: {txid}");

    // Step 3: fetch + check the signed receipt
    var (receipt, receiptUrl) = await client.FetchReceiptAsync(txid, paid);
    Console.WriteLine($"[3/3] GET {receiptUrl} -> 200");
    Console.WriteLine($"      receipt: scheme={receipt.GetProperty("scheme").GetString()} txid={receipt.GetProperty("txid").GetString()}");
    Console.WriteLine("      note: gateway_signature not verified here; see packages/buyer-sdk verify_receipt");
    Console.WriteLine("OK");
    return 0;
}
catch (KasGateException e)
{
    Console.Error.WriteLine($"error: {e.Message}");
    return e.ExitCode;
}
