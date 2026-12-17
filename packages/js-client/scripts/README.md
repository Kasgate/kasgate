# Channel-script template

`channel-template.json` is the language-neutral bytecode skeleton of the locked `apps/gateway/app/channels/channel.sil`.
`gen-channel-script.py` writes `src/channel-script.ts` from that JSON (the `PARTS` array). `channel-template-v1-150bps.json` is the skeleton of the earlier 1.5 % covenant (`LEGACY_PARTS_150BPS`), kept so channels opened on it still render and close at 150 bps. Run it from this directory:

```bash
python3 gen-channel-script.py
```

Do not edit `PARTS` by hand. The TypeScript renderer pins testnet-10 (`network` 0x02, `kaspatest:` addresses). The JS caller must still apply the gateway-pinned `treasury_spk`, `timeoutDaa` (864000) and `maxMinerFee` (2_000_000) from `ChannelParams`.

## Re-deriving the JSON (only if `channel.sil` changes)

1. Confirm `sha256sum` of `apps/gateway/app/channels/channel.sil` is still
   `239012b18f9a2ff97dcc2a2a677ed750dd55cc56ab27d57d074c850969e49338`. If the source changed, the pin in
   `app/channels/covenant.py`, `packages/js-client/src/constants.ts` and this JSON must be updated together.
2. Build `silverc` from silverscript-lang 1.0.2 at git commit `7eb0463` (do not commit the binary):

   ```bash
   cargo build --release -p silverscript-lang --bin silverc
   ```

3. Run `python3 derive-channel-template.py` (kaspa==2.1.0 installed). It automates the steps below: it compiles the source with
   sentinel constructor arguments, writes `channel-template.json` and proves the template against the compiler on 400 random
   variants. Then run `gen-channel-script.py` and `tests/fixtures/channel-script/regen_vectors.py`. (Manual route:)
   Compile the source with sentinel constructor arguments whose canonical push encodings are unique
   byte strings. Locate every occurrence of those encodings in the compiled bytecode, split it into
   constant segments and argument slots, and write the result as `channel-template.json`. Prove the
   new template against `silverc` on many argument variants (every script-num size class, all 256
   network bytes at the template layer, treasury lengths, and a large random corpus) before
   regenerating the TypeScript and the fixtures under `tests/fixtures/channel-script/`.
