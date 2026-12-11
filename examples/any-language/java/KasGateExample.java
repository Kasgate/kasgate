import java.util.List;

/**
 * 3-step KasGate HTTP 402 flow on Java 11+ with the JDK only:
 *
 * <pre>
 *   javac -d out *.java
 *   KASGATE_PREPAID_TOKEN='&lt;X-KasGate-Prepaid value&gt;' java -cp out KasGateExample
 * </pre>
 *
 * Optional: KASGATE_GATEWAY_URL, KASGATE_ENDPOINT_PATH, KASGATE_ENCRYPTED=1, KASGATE_REQUEST_TARGET,
 * KASGATE_TIMEOUT_SECONDS. Exit codes: 0 ok, 1 request/protocol failure, 2 configuration error (including a missing
 * KASGATE_PREPAID_TOKEN).
 */
public final class KasGateExample {
    private KasGateExample() {}

    public static void main(String[] args) {
        try {
            System.exit(run());
        } catch (KasGateClient.KasGateException e) {
            System.err.println("error: " + e.getMessage());
            System.exit(e.exitCode);
        }
    }

    private static int run() throws KasGateClient.KasGateException {
        KasGateClient client = KasGateClient.fromEnv();
        String url = client.endpointUrl();

        // Step 1: unpaid call -> 402 + PAYMENT-REQUIRED
        KasGateClient.Reply first = client.requestChallenge();
        System.out.println("[1/3] GET " + url + " -> " + first.status);
        if (first.status != 402) {
            throw new KasGateClient.KasGateException("expected 402 Payment Required, got HTTP " + first.status);
        }
        KasGateClient.Challenge challenge = KasGateClient.parseChallenge(first);
        List<String> schemes = challenge.schemes;
        System.out.println("      PAYMENT-REQUIRED (" + challenge.source + "): x402Version=" + challenge.version
                + " schemes=" + String.join(",", schemes));
        if (!client.hasToken()) {
            throw new KasGateClient.KasGateException("set KASGATE_PREPAID_TOKEN (a signed X-KasGate-Prepaid value) to run steps 2-3", 2);
        }

        // Step 2: retry with X-KasGate-Prepaid (+ optional Private 402 headers)
        KasGateClient.Reply paid = client.payWithPrepaid();
        System.out.println("[2/3] GET " + url + " + X-KasGate-Prepaid -> " + paid.status);
        if (paid.status < 200 || paid.status > 299) {
            throw new KasGateClient.KasGateException("paid retry failed with HTTP " + paid.status);
        }
        String body = paid.body.trim();
        System.out.println("      body: " + (body.length() > 200 ? body.substring(0, 200) : body));
        String txid = KasGateClient.receiptTxid(paid);
        System.out.println("      txid: " + txid);

        // Step 3: fetch + check the signed receipt
        String receiptUrl = client.fetchReceipt(txid, paid);
        System.out.println("[3/3] GET " + receiptUrl + " -> 200");
        System.out.println("      receipt: scheme=" + KasGateClient.RECEIPT_SCHEME + " txid=" + txid);
        System.out.println("      note: gateway_signature not verified here; see packages/buyer-sdk verify_receipt");
        System.out.println("OK");
        return 0;
    }
}
