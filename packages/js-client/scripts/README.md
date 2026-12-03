# Channel-script template

`channel-template.json` is the language-neutral bytecode skeleton of the locked `apps/gateway/app/channels/channel.sil`.
`gen-channel-script.py` writes `src/channel-script.ts` from that JSON (the `PARTS` array). Run it from this directory:

```bash
python3 gen-channel-script.py
```

Do not edit `PARTS` by hand. The TypeScript renderer pins testnet-10 (`network` 0x02, `kaspatest:` addresses). The JS caller must still apply the gateway-pinned `treasury_spk`, `timeoutDaa` (864000) and `maxMinerFee` (2_000_000) from `ChannelParams`.

## Re-deriving the JSON (only if `channel.sil` changes)

1. Confirm `sha256sum` of `apps/gateway/app/channels/channel.sil` is still
   `76c21489e2570db2bc0ade5c46e0f6d2e6d62ce0bc3789246b26a612c71a904a`. If the source changed, the pin in
   `app/channels/covenant.py`, `packages/js-client/src/constants.ts` and this JSON must be updated together.
2. Build `silverc` from silverscript-lang 1.0.2 at git commit `7eb0463` (do not commit the binary):

   ```bash
   cargo build --release -p silverscript-lang --bin silverc
   ```

3. Compile the source with sentinel constructor arguments whose canonical push encodings are unique
   byte strings. Locate every occurrence of those encodings in the compiled bytecode, split it into
   constant segments and argument slots, and write the result as `channel-template.json`. Prove the
   new template against `silverc` on many argument variants (every script-num size class, all 256
   network bytes at the template layer, treasury lengths, and a large random corpus) before
   regenerating the TypeScript and the fixtures under `tests/fixtures/channel-script/`.
