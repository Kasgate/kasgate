// zkr: trial-only Groth16 setup, prove and verify for the kasgate ZK receipts trial.
//
//	go run ./cmd/zkr info
//	go run ./cmd/zkr setup -keys DIR      # writes DIR/pk.gnark.bin (NOT committed) + ../artifacts/{vk.*,setup.json}
//	go run ./cmd/zkr prove -keys DIR -case n2_fixtures   # writes ../artifacts/proofs/<case>.json
//	go run ./cmd/zkr verify -proof ../artifacts/proofs/n2_fixtures.json
//
// Run from research/zk-receipts/circuit. The setup is a single-party, trial-only ceremony:
// gnark samples the toxic waste from crypto/rand in memory and never writes it out.
package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"flag"
	"fmt"
	"math/big"
	"os"
	"path/filepath"
	"runtime"
	"runtime/debug"

	"github.com/consensys/gnark-crypto/ecc"
	"github.com/consensys/gnark/backend/groth16"
	"github.com/consensys/gnark/frontend"

	zk "github.com/Kasgate/kasgate/research/zk-receipts/circuit"
)

func die(err error) {
	fmt.Fprintln(os.Stderr, "error:", err)
	os.Exit(1)
}

func depVersion(path string) string {
	if bi, ok := debug.ReadBuildInfo(); ok {
		for _, d := range bi.Deps {
			if d.Path == path {
				return d.Version
			}
		}
	}
	return "unknown"
}

func sha(b []byte) string { s := sha256.Sum256(b); return hex.EncodeToString(s[:]) }

func main() {
	if len(os.Args) < 2 {
		die(fmt.Errorf("usage: zkr info|setup|prove|verify"))
	}
	fs := flag.NewFlagSet(os.Args[1], flag.ExitOnError)
	keys := fs.String("keys", "", "directory OUTSIDE the repo for the proving key")
	caseName := fs.String("case", "", "vector case name")
	proofPath := fs.String("proof", "", "proof json")
	_ = fs.Parse(os.Args[2:])

	switch os.Args[1] {
	case "info":
		ccs, err := zk.Compile()
		if err != nil {
			die(err)
		}
		d, _ := zk.R1CSDigest(ccs)
		fmt.Printf("constraints=%d public=%d secret=%d internal=%d r1cs_sha256=%s\n",
			ccs.GetNbConstraints(), ccs.GetNbPublicVariables()-1, ccs.GetNbSecretVariables(), ccs.GetNbInternalVariables(), d)
	case "setup":
		if *keys == "" {
			die(fmt.Errorf("-keys DIR required"))
		}
		ccs, err := zk.Compile()
		if err != nil {
			die(err)
		}
		pk, vk, err := groth16.Setup(ccs)
		if err != nil {
			die(err)
		}
		var pkb, vkb bytes.Buffer
		if _, err := pk.WriteRawTo(&pkb); err != nil {
			die(err)
		}
		if _, err := vk.WriteRawTo(&vkb); err != nil {
			die(err)
		}
		vkArk, err := zk.VKArk(vk)
		if err != nil {
			die(err)
		}
		if err := os.MkdirAll(*keys, 0o700); err != nil {
			die(err)
		}
		if err := os.WriteFile(filepath.Join(*keys, "pk.gnark.bin"), pkb.Bytes(), 0o600); err != nil {
			die(err)
		}
		_ = os.MkdirAll(zk.ArtifactsDir, 0o755)
		if err := os.WriteFile(zk.VKPath, vkb.Bytes(), 0o644); err != nil {
			die(err)
		}
		if err := os.WriteFile(zk.VKArkPath, []byte(hex.EncodeToString(vkArk)+"\n"), 0o644); err != nil {
			die(err)
		}
		d, _ := zk.R1CSDigest(ccs)
		info := zk.SetupInfo{
			Note:         "TRIAL-ONLY single-party Groth16 setup (gnark groth16.Setup, toxic waste sampled from crypto/rand in memory and discarded). Whoever ran it could in principle have kept the toxic waste and forge proofs. Not for production or mainnet. The proving key is not committed; it is pinned by pk_sha256.",
			Gnark:        depVersion("github.com/consensys/gnark"),
			GnarkCrypto:  depVersion("github.com/consensys/gnark-crypto"),
			Go:           runtime.Version(),
			Curve:        "BN254",
			Constraints:  ccs.GetNbConstraints(),
			PublicInputs: []string{"root_fe", "n"},
			R1CSSha256:   d,
			PKSha256:     sha(pkb.Bytes()),
			PKBytes:      int64(pkb.Len()),
			VKSha256:     sha(vkb.Bytes()),
			VKArkSha256:  sha(vkArk),
			VKArkBytes:   len(vkArk),
		}
		if err := zk.WriteJSON(zk.SetupPath, info); err != nil {
			die(err)
		}
		fmt.Printf("setup done: constraints=%d pk=%d bytes (sha256 %s) vk_ark=%d bytes\n", info.Constraints, info.PKBytes, info.PKSha256, info.VKArkBytes)
	case "prove":
		if *keys == "" || *caseName == "" {
			die(fmt.Errorf("-keys DIR and -case NAME required"))
		}
		vecs, err := zk.LoadVectors(zk.VectorsPath)
		if err != nil {
			die(err)
		}
		c, ok := vecs.Cases[*caseName]
		if !ok {
			die(fmt.Errorf("unknown case %q", *caseName))
		}
		ds, err := c.DigestBytes()
		if err != nil {
			die(err)
		}
		assign, err := zk.Assignment(ds)
		if err != nil {
			die(err)
		}
		if assign.Root.(*big.Int).String() != c.RootFE {
			die(fmt.Errorf("Go root %s != vectors.json %s", assign.Root, c.RootFE))
		}
		ccs, err := zk.Compile()
		if err != nil {
			die(err)
		}
		pkRaw, err := os.ReadFile(filepath.Join(*keys, "pk.gnark.bin"))
		if err != nil {
			die(err)
		}
		pk := groth16.NewProvingKey(ecc.BN254)
		if _, err := pk.ReadFrom(bytes.NewReader(pkRaw)); err != nil {
			die(err)
		}
		vk, err := zk.LoadVK(zk.VKPath)
		if err != nil {
			die(err)
		}
		w, err := frontend.NewWitness(assign, ecc.BN254.ScalarField())
		if err != nil {
			die(err)
		}
		proof, err := groth16.Prove(ccs, pk, w)
		if err != nil {
			die(err)
		}
		pub, _ := w.Public()
		if err := groth16.Verify(proof, vk, pub); err != nil {
			die(err)
		}
		var pb bytes.Buffer
		if _, err := proof.WriteRawTo(&pb); err != nil {
			die(err)
		}
		pa, err := zk.ProofArk(proof)
		if err != nil {
			die(err)
		}
		vkArk, _ := zk.VKArk(vk)
		out := zk.ProofFile{
			Case: *caseName, N: c.N, BatchRoot: c.BatchRoot, RootFE: c.RootFE,
			PublicFrLE: []string{hex.EncodeToString(zk.FrLE(assign.Root.(*big.Int))), hex.EncodeToString(zk.FrLE(big.NewInt(int64(c.N))))},
			ProofGnark: hex.EncodeToString(pb.Bytes()), ProofArk: hex.EncodeToString(pa), VKArkSha: sha(vkArk),
		}
		if out.PublicFrLE[0] != c.PublicFr[0] || out.PublicFrLE[1] != c.PublicFr[1] {
			die(fmt.Errorf("public Fr encoding differs from vectors.json"))
		}
		p := filepath.Join(zk.ProofsDir, *caseName+".json")
		if err := zk.WriteJSON(p, out); err != nil {
			die(err)
		}
		fmt.Printf("proved and verified %s (n=%d) -> %s\n", *caseName, c.N, p)
	case "verify":
		pf, err := zk.LoadProofFile(*proofPath)
		if err != nil {
			die(err)
		}
		vk, err := zk.LoadVK(zk.VKPath)
		if err != nil {
			die(err)
		}
		proof, err := pf.GnarkProof()
		if err != nil {
			die(err)
		}
		root, _ := new(big.Int).SetString(pf.RootFE, 10)
		pub, err := zk.PublicWitness(root, big.NewInt(int64(pf.N)))
		if err != nil {
			die(err)
		}
		if err := groth16.Verify(proof, vk, pub); err != nil {
			die(err)
		}
		fmt.Printf("OK %s n=%d root=%s\n", pf.Case, pf.N, pf.BatchRoot)
	default:
		die(fmt.Errorf("unknown command %q", os.Args[1]))
	}
}
