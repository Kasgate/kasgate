import java.io.IOException;
import java.net.URI;
import java.net.URLEncoder;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Base64;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Thin KasGate HTTP 402 helper: Java 11+, JDK only (java.net.http), testnet-10 only.
 *
 * <ol>
 *   <li>GET gateway + endpoint -> 402 + PAYMENT-REQUIRED (Base64 JSON) / JSON challenge body
 *   <li>retry + X-KasGate-Prepaid: token -> 200 + X-KasGate-Prepaid-Receipt (Base64 JSON with debitId)
 *   <li>GET /v1/receipts/{txid} (prepaid:debitId) -> signed kasgate-receipt-v1
 * </ol>
 *
 * <p>The token is the whole X-KasGate-Prepaid header value, Base64(JSON{nonce, signature}). Its signature covers a
 * single-use per-call debit challenge, so a fresh token is needed for every paid call (the Python SDK in
 * packages/buyer-sdk, KasGateClient.prepaid_request, signs it for you). This helper only sends the token: it never
 * signs, stores or prints it.
 *
 * <p>The JDK has no JSON parser, so the few fields read here are pulled out with a deliberately tiny string extractor
 * ({@link #jsonString}). Use Jackson or Gson once you need more than these checks.
 */
public final class KasGateClient {
    public static final String DEFAULT_GATEWAY_URL = "https://gw-kasgate.dagvault.io";
    public static final String DEFAULT_ENDPOINT_PATH = "/p/kas-price";
    public static final String HEADER_PAYMENT_REQUIRED = "PAYMENT-REQUIRED";
    public static final String HEADER_PREPAID = "X-KasGate-Prepaid";
    public static final String HEADER_PREPAID_RECEIPT = "X-KasGate-Prepaid-Receipt";
    public static final String HEADER_RESPONSE_HASH = "X-KasGate-Response-Hash";
    public static final String HEADER_ENCRYPTED = "X-KasGate-Encrypted"; // Private 402: exactly "1"
    public static final String HEADER_REQUEST_TARGET = "X-KasGate-Request-Target"; // Private 402: optional hint
    public static final String RECEIPT_SCHEME = "kasgate-receipt-v1";

    // 64-hex on-chain txid, or prepaid:<uuid>: the only ids spliced into /v1/receipts/{txid}.
    private static final Pattern TXID_RE = Pattern.compile(
            "^(?:[0-9a-f]{64}|prepaid:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$");
    private static final Pattern LOCAL_HTTP = Pattern.compile("^http://(127\\.0\\.0\\.1|localhost|\\[::1\\])(:\\d+)?(/.*)?$");

    /** Failure with a process exit code: 1 = request/protocol failure, 2 = configuration error. */
    public static final class KasGateException extends Exception {
        private static final long serialVersionUID = 1L;
        public final int exitCode;

        public KasGateException(String message, int exitCode) {
            super(message);
            this.exitCode = exitCode;
        }

        public KasGateException(String message) {
            this(message, 1);
        }
    }

    /** A finished HTTP response; header names are lower-cased. */
    public static final class Reply {
        public final int status;
        public final Map<String, String> headers;
        public final String body;

        Reply(int status, Map<String, String> headers, String body) {
            this.status = status;
            this.headers = headers;
            this.body = body;
        }

        public String header(String name) {
            String value = headers.get(name.toLowerCase(Locale.ROOT));
            return value == null ? "" : value.trim();
        }
    }

    /** The decoded 402 offer. */
    public static final class Challenge {
        public final String source; // "header" or "body"
        public final String version;
        public final List<String> schemes;

        Challenge(String source, String version, List<String> schemes) {
            this.source = source;
            this.version = version;
            this.schemes = schemes;
        }
    }

    public final String gatewayUrl;
    public final String endpointPath;
    private final String prepaidToken; // never printed
    private final boolean encrypted;
    private final String requestTarget;
    private final Duration timeout;
    private final HttpClient http;

    /** Reads KASGATE_GATEWAY_URL, KASGATE_ENDPOINT_PATH, KASGATE_PREPAID_TOKEN, KASGATE_ENCRYPTED, KASGATE_REQUEST_TARGET
     *  and KASGATE_TIMEOUT_SECONDS from the environment. */
    public static KasGateClient fromEnv() throws KasGateException {
        String base = envOr("KASGATE_GATEWAY_URL", DEFAULT_GATEWAY_URL);
        while (base.endsWith("/")) {
            base = base.substring(0, base.length() - 1);
        }
        String path = envOr("KASGATE_ENDPOINT_PATH", DEFAULT_ENDPOINT_PATH);
        if (!path.startsWith("/")) {
            path = "/" + path;
        }
        // The token rides in a header: never send it over cleartext HTTP to a remote host.
        if (!base.startsWith("https://") && !LOCAL_HTTP.matcher(base).matches()) {
            throw new KasGateException("KASGATE_GATEWAY_URL must be https:// (http:// is only allowed for localhost)", 2);
        }
        String target = envOr("KASGATE_REQUEST_TARGET", "");
        for (int i = 0; i < target.length(); i++) {
            if (Character.isISOControl(target.charAt(i))) {
                throw new KasGateException("KASGATE_REQUEST_TARGET contains control characters", 2);
            }
        }
        double seconds;
        try {
            seconds = Double.parseDouble(envOr("KASGATE_TIMEOUT_SECONDS", "20"));
        } catch (NumberFormatException e) {
            seconds = -1;
        }
        if (!(seconds > 0)) {
            throw new KasGateException("KASGATE_TIMEOUT_SECONDS must be a positive number", 2);
        }
        String flag = envOr("KASGATE_ENCRYPTED", "").toLowerCase(Locale.ROOT);
        return new KasGateClient(
                base,
                path,
                envOr("KASGATE_PREPAID_TOKEN", ""),
                flag.equals("1") || flag.equals("true") || flag.equals("yes"),
                target,
                Duration.ofMillis((long) (seconds * 1000)));
    }

    private KasGateClient(String gatewayUrl, String endpointPath, String token, boolean encrypted, String target, Duration timeout) {
        this.gatewayUrl = gatewayUrl;
        this.endpointPath = endpointPath;
        this.prepaidToken = token;
        this.encrypted = encrypted;
        this.requestTarget = target;
        this.timeout = timeout;
        // HttpClient never follows redirects by default (Redirect.NEVER), so a 3xx cannot carry the token elsewhere.
        this.http = HttpClient.newBuilder().connectTimeout(timeout).followRedirects(HttpClient.Redirect.NEVER).build();
    }

    private static String envOr(String name, String fallback) {
        String value = System.getenv(name);
        return value == null || value.trim().isEmpty() ? fallback : value.trim();
    }

    public String endpointUrl() {
        return gatewayUrl + endpointPath;
    }

    public boolean hasToken() {
        return !prepaidToken.isEmpty();
    }

    @Override
    public String toString() {
        return "KasGateClient[" + endpointUrl() + "]"; // never include the token
    }

    /** GET with explicit connect + request timeouts. */
    public Reply get(String url, Map<String, String> headers) throws KasGateException {
        HttpRequest.Builder request = HttpRequest.newBuilder(URI.create(url)).timeout(timeout).GET();
        headers.forEach(request::header);
        try {
            HttpResponse<String> response = http.send(request.build(), HttpResponse.BodyHandlers.ofString(StandardCharsets.UTF_8));
            Map<String, String> lower = new LinkedHashMap<>();
            response.headers().map().forEach((k, v) -> lower.put(k.toLowerCase(Locale.ROOT), v.get(0)));
            return new Reply(response.statusCode(), lower, response.body());
        } catch (IOException e) {
            throw new KasGateException("GET " + url + " failed: " + e.getClass().getSimpleName());
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new KasGateException("GET " + url + " interrupted");
        }
    }

    /** Optional Private 402 headers; sent on the 402 probe and on the paid retry. */
    public Map<String, String> private402Headers() {
        Map<String, String> headers = new LinkedHashMap<>();
        if (encrypted) {
            headers.put(HEADER_ENCRYPTED, "1");
        }
        if (!requestTarget.isEmpty()) {
            headers.put(HEADER_REQUEST_TARGET, requestTarget);
        }
        return headers;
    }

    /** Step 1: unpaid call; a payment-gated endpoint answers 402. */
    public Reply requestChallenge() throws KasGateException {
        return get(endpointUrl(), private402Headers());
    }

    /**
     * The PAYMENT-REQUIRED header is Base64 JSON (raw JSON is tolerated); prepaid-only endpoints send no header, so
     * fall back to the JSON body.
     */
    public static Challenge parseChallenge(Reply reply) throws KasGateException {
        String header = reply.header(HEADER_PAYMENT_REQUIRED);
        String json;
        try {
            json = header.isEmpty() ? reply.body : header.startsWith("{") ? header : decodeBase64(header);
        } catch (IllegalArgumentException e) {
            throw new KasGateException("402 response carries no readable PAYMENT-REQUIRED header or JSON challenge");
        }
        if (!json.trim().startsWith("{")) {
            throw new KasGateException("402 response carries no readable PAYMENT-REQUIRED header or JSON challenge");
        }
        String version = jsonNumberOrString(json, "x402Version");
        // accepts[].scheme when there is an accepts array, else the flat top-level scheme
        String accepts = jsonArray(json, "accepts");
        List<String> schemes = new ArrayList<>();
        Matcher m = Pattern.compile("\"scheme\"\\s*:\\s*\"([^\"]*)\"").matcher(accepts.isEmpty() ? json : accepts);
        while (m.find()) {
            schemes.add(m.group(1));
        }
        return new Challenge(header.isEmpty() ? "body" : "header", version.isEmpty() ? "?" : version, schemes);
    }

    /** Step 2: retry the same request with the prepaid debit header. */
    public Reply payWithPrepaid() throws KasGateException {
        if (!hasToken()) {
            throw new KasGateException("KASGATE_PREPAID_TOKEN is not set", 2);
        }
        Map<String, String> headers = private402Headers();
        headers.put(HEADER_PREPAID, prepaidToken);
        return get(endpointUrl(), headers);
    }

    /** Reject anything but a 64-hex txid or prepaid:<uuid>: the id is spliced into a URL path. */
    public static String validateTxid(String txid) throws KasGateException {
        if (txid == null || !TXID_RE.matcher(txid).matches()) {
            throw new KasGateException("receipt id from the gateway has an unexpected format; refusing to use it in a URL");
        }
        return txid;
    }

    /** prepaid:<debitId> from X-KasGate-Prepaid-Receipt. */
    public static String receiptTxid(Reply paid) throws KasGateException {
        String header = paid.header(HEADER_PREPAID_RECEIPT);
        if (header.isEmpty()) {
            throw new KasGateException("paid response has no " + HEADER_PREPAID_RECEIPT + " header");
        }
        String json;
        try {
            json = decodeBase64(header);
        } catch (IllegalArgumentException e) {
            throw new KasGateException(HEADER_PREPAID_RECEIPT + " header is malformed");
        }
        String status = jsonString(json, "status");
        if (!"debited".equals(status)) {
            throw new KasGateException("prepaid debit status is \"" + status + "\", expected \"debited\"");
        }
        return validateTxid("prepaid:" + jsonString(json, "debitId"));
    }

    public String receiptUrl(String txid) throws KasGateException {
        return gatewayUrl + "/v1/receipts/" + URLEncoder.encode(validateTxid(txid), StandardCharsets.UTF_8);
    }

    /**
     * Step 3: GET /v1/receipts/{txid} and run the checks that need no key material: scheme, txid and, when the paid
     * response carried X-KasGate-Response-Hash, the response hash. gateway_signature is NOT verified here; use
     * verify_receipt from packages/buyer-sdk (or verifyReceipt from packages/js-client) for that.
     */
    public String fetchReceipt(String txid, Reply paid) throws KasGateException {
        String url = receiptUrl(txid);
        Reply reply = get(url, new LinkedHashMap<>());
        if (reply.status != 200) {
            throw new KasGateException("GET " + url + " -> " + reply.status + " (receipt not available)");
        }
        String json = reply.body;
        if (!json.trim().startsWith("{")) {
            throw new KasGateException("receipt response is not JSON");
        }
        if (!RECEIPT_SCHEME.equals(jsonString(json, "scheme"))) {
            throw new KasGateException("receipt scheme is not " + RECEIPT_SCHEME);
        }
        if (!txid.equals(jsonString(json, "txid"))) {
            throw new KasGateException("receipt txid does not match the requested txid");
        }
        String expected = paid.header(HEADER_RESPONSE_HASH).toLowerCase(Locale.ROOT);
        if (!expected.isEmpty() && !expected.equals(jsonString(json, "response_sha256"))) {
            throw new KasGateException("receipt response_sha256 does not match X-KasGate-Response-Hash");
        }
        return url;
    }

    private static String decodeBase64(String value) {
        return new String(Base64.getDecoder().decode(value), StandardCharsets.UTF_8);
    }

    /** The first "key": "value" string in the document ("" when absent). Minimal on purpose; see the class comment. */
    static String jsonString(String json, String key) {
        Matcher m = Pattern.compile("\"" + Pattern.quote(key) + "\"\\s*:\\s*\"([^\"]*)\"").matcher(json);
        return m.find() ? m.group(1) : "";
    }

    /** The raw text of the first "key": [...] array ("" when absent); brackets inside strings are skipped. */
    private static String jsonArray(String json, String key) {
        Matcher m = Pattern.compile("\"" + Pattern.quote(key) + "\"\\s*:\\s*\\[").matcher(json);
        if (!m.find()) {
            return "";
        }
        int depth = 0;
        boolean inString = false;
        for (int i = m.end() - 1; i < json.length(); i++) {
            char c = json.charAt(i);
            if (inString) {
                if (c == '\\') {
                    i++;
                } else if (c == '"') {
                    inString = false;
                }
            } else if (c == '"') {
                inString = true;
            } else if (c == '[') {
                depth++;
            } else if (c == ']' && --depth == 0) {
                return json.substring(m.end() - 1, i + 1);
            }
        }
        return "";
    }

    private static String jsonNumberOrString(String json, String key) {
        Matcher m = Pattern.compile("\"" + Pattern.quote(key) + "\"\\s*:\\s*\"?([^\",}\\s]*)").matcher(json);
        return m.find() ? m.group(1) : "";
    }
}
