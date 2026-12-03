# TN10 results (testnet-10 only)

Node: rusty-kaspa/kaspad server version **2.1.0**, network `testnet-10`, virtual DAA **639,639,551** (> Toccata TN10 activation 467,579,632). Covenant genesis, `OpInputCovenantId`, CSFS (`checkMsgSig`) and the relative-age lock were all accepted by the node in real transactions below.

Byte identity: silverc v1.0.2 (7eb0463) redeem script sha256 `44ad72e7bbbaad69cdcccf8175044207ddaabd1c9fe87d637844c9be0f6c552a` vs SDK-bundled compiler `44ad72e7bbbaad69cdcccf8175044207ddaabd1c9fe87d637844c9be0f6c552a` -> **identical = True**. The v1.0.2 artifact was used for all txs.

Funding: faucet-tn10.kaspanet.io sits behind a Cloudflare human check (HTTP 403 to curl), so it was not used; one transfer of 40 TKAS from buyer.key (txid 5d65b9f26ef4e11226c839be4e198650579044f01b73740ecba05e12e90d8119). Net cost after sweep-back: 0.6225 TKAS (fees); 39.3775 TKAS remains at the channels_tn10 address.

## Cases (channel A: 3 KAS, settled 0.6 KAS, fee 0.2 KAS; channel B: 1 KAS; timeout 600 DAA)

| case | expected | actual | txid / node message |
|---|---|---|---|
| close: output 1 (treasury fee) absent | rejected | rejected | Rejected transaction 5d7a38cc5d95c2a08cc6b3233bb4cbae37913dab535f7460b66c1859e792e44d: failed to verify the signature script: script ran, but verification failed |
| close: treasury fee 1 sompi short | rejected | rejected | Rejected transaction 528a7d9abb250e00781b675ed05e9958119857dd977be7933706ef26212f3f22: failed to verify the signature script: script ran, but verification failed |
| close: wrong seller tx signature (TXSIG) | rejected | rejected | Rejected transaction 7877d3a10f0cedb98b16b4aca6e29d36ff61d58d4f677e5e7575565328fa221f: failed to verify the signature script: script ran, but verification failed |
| close: zeroed/missing seller tx signature (TXSIG) | rejected | rejected | Rejected transaction 7877d3a10f0cedb98b16b4aca6e29d36ff61d58d4f677e5e7575565328fa221f: failed to verify the signature script: invalid hash type 0x00 |
| refund before timeout (utxo age 38 < 600) | rejected | rejected | Rejected transaction c5494fda7ff53f83dca4c069902f97033a1cf3882dafe8735c963aca4dcfe659: one of the transaction sequence locks conditions was not met |
| close: exact fee, 3 outputs | accepted | accepted | 7877d3a10f0cedb98b16b4aca6e29d36ff61d58d4f677e5e7575565328fa221f |
| refund after timeout: wrong buyer tx signature (TXSIG) | rejected | rejected | Rejected transaction bec62ec9ecea360b4b36b19d13d1f9a175268898c00d987bc9eb5efc37e0feed: failed to verify the signature script: script ran, but verification failed |
| refund after timeout: correct buyer signature | accepted | accepted | bec62ec9ecea360b4b36b19d13d1f9a175268898c00d987bc9eb5efc37e0feed |

Opens: f5148ce71ee48bb7173016da0fe9c8474c8a61c3957ba89b0a03d1ed5719d767 (open 300000000 sompi), 6c3d1ed8868878d695d227250d6d77aa0c356bbd8949f6259dfb0b5ce85e41e4 (open 100000000 sompi)

Notes: a rejected tx has no txid on-chain (the id in the node message is the would-be id). The wrong-seller-signature case has the same would-be id as the accepted close because the id excludes the signature script. 'script ran, but verification failed' does not name the failing `require`; each negative case differs from the accepted spend by exactly one fault, so the verdict is attributable. The zeroed signature is rejected earlier as 'invalid hash type 0x00'. TXSIG checks are therefore covered for real on-chain (seller close, buyer refund).

## Mass (limit for standard txs = 100,000)

`est` = SDK `calculate_transaction_mass` on the real signed tx shape (what the wallet uses; storage + compute). `value-only` = SDK `calculate_storage_mass` on amounts alone. The node's verdict is authoritative: all of these closes that were representable under the contract were **accepted** by the node mempool (standard).

| case | outputs (KAS) | est mass | value-only storage mass | node |
|---|---|---|---|---|
| 2-out payout 0.2 KAS | [0.2, 0.2] | 2440 | 75610 | accepted (731b308017e11a291b7262beffb7f61023d407236e4ec62fbaa50d82f1528597) |
| 3-out payout 0.2 KAS change 0.2 KAS | [0.2, 0.2, 0.2] | 84428 | - | rejected by the CONTRACT (change 0.2 KAS is below 0.2 KAS + max_miner_fee, so only the 2-output form is valid), not by mass |
| 3-out payout 0.2 KAS change 0.6 KAS | [0.2, 0.2, 0.6] | 77064 | 106766 | accepted (1197976c1c212aad2f005574995f281be12596db034206ccf8c069861f1c7d6d) |
| 2-out payout 0.6 KAS | [0.6, 0.2] | 17284 | 54321 | accepted (cea44f4891c02c662d9cdff9ca8c286cc8f7480e6e6b38aa5898a7326b31fd6d) |
| 3-out payout 0.6 KAS change 0.2 KAS | [0.6, 0.2, 0.2] | 77064 | - | rejected by the CONTRACT (change 0.2 KAS is below 0.2 KAS + max_miner_fee, so only the 2-output form is valid), not by mass |
| 3-out payout 0.6 KAS change 0.6 KAS | [0.6, 0.2, 0.6] | 54964 | 76240 | accepted (764fccd34fcd102d233c84f1c2bd3dfc350a4c4c31bf33d5f8eb4c1445780fb7) |
| 3-out payout 0.2 KAS change 0.22 KAS | [0.2, 0.2, 0.22] | 81962 | n/a (change 0.22) | accepted (01da02e73c00aea76ee199fdd955231cb7b6e4f525afcb083aa214eb8fb8f3d3) |
| 3-out payout 0.6 KAS change 0.22 KAS | [0.6, 0.2, 0.22] | 73286 | n/a (change 0.22) | accepted (08633f8cec6a6f50703ddc4a0747eaa1addee4dfc937259e8e4869135e542898) |

Compute vs storage split: the SDK exposes only the combined estimate and the value-only storage figure, so a separate compute-mass number is not reported **[unverified]**. The 2-output 0.2 KAS case shows est 2,440 while the value-only formula gives 75,610; the estimator and value-only function disagree on small-output cases, so rely on the node verdicts.
