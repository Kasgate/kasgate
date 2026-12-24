// zkrbatch: trial-only helper for the batch + receipt signature verifier.
//
//	go run ./cmd/zkrbatch verify -proof-stdin        # one JSON request per line on stdin, one JSON reply per line
//	go run ./cmd/zkrbatch prove -keys DIR -digests FILE -out FILE   # needs the uncommitted trial proving key
//
// verify reads {"proof_gnark_hex": "...", "root_fe": "...", "n": N} lines and answers {"ok": bool, "error": "..."}.
// It checks the Groth16 proof against the committed trial verifying key and the public inputs [root_fe, N].
// Research only: the setup is a trial only single party trusted setup. Nothing here touches a network.
package main

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"math/big"
	"os"
	"path/filepath"

	"github.com/consensys/gnark-crypto/ecc"
	"github.com/consensys/gnark/backend/groth16"
	"github.com/consensys/gnark/frontend"

	zk "github.com/Kasgate/kasgate/research/zk-receipts/circuit"
)

type request struct {
	ProofGnark string      `json:"proof_gnark_hex"`
	RootFE     string      `json:"root_fe"`
	N          json.Number `json:"n"`
}

type reply struct {
	OK    bool   `json:"ok"`
	Error string `json:"error,omitempty"`
}

func check(vk groth16.VerifyingKey, req request) error {
	raw, err := hex.DecodeString(req.ProofGnark)
	if err != nil {
		return errors.New("proof is not hex")
	}
	proof := groth16.NewProof(ecc.BN254)
	if _, err := proof.ReadFrom(bytes.NewReader(raw)); err != nil {
		return fmt.Errorf("proof does not decode: %v", err)
	}
	if _, err := zk.ProofArk(proof); err != nil {
		return fmt.Errorf("proof rejected: %v", err)
	}
	root, ok := new(big.Int).SetString(req.RootFE, 10)
	if !ok || root.Sign() < 0 {
		return errors.New("root_fe is not a non negative decimal integer")
	}
	n, ok := new(big.Int).SetString(req.N.String(), 10)
	if !ok {
		return errors.New("n is not an integer")
	}
	pub, err := zk.PublicWitness(root, n)
	if err != nil {
		return fmt.Errorf("public inputs rejected: %v", err)
	}
	if err := groth16.Verify(proof, vk, pub); err != nil {
		return errors.New("groth16 verification failed")
	}
	return nil
}

func runVerify(vkPath string) error {
	vk, err := zk.LoadVK(vkPath)
	if err != nil {
		return err
	}
	if _, err := zk.VKArk(vk); err != nil {
		return err
	}
	in := bufio.NewScanner(os.Stdin)
	in.Buffer(make([]byte, 1<<20), 1<<20)
	out := bufio.NewWriter(os.Stdout)
	defer out.Flush()
	enc := json.NewEncoder(out)
	for in.Scan() {
		line := bytes.TrimSpace(in.Bytes())
		if len(line) == 0 {
			continue
		}
		var req request
		dec := json.NewDecoder(bytes.NewReader(line))
		dec.UseNumber()
		var res reply
		if err := dec.Decode(&req); err != nil {
			res = reply{Error: "bad request json"}
		} else if err := check(vk, req); err != nil {
			res = reply{Error: err.Error()}
		} else {
			res = reply{OK: true}
		}
		if err := enc.Encode(res); err != nil {
			return err
		}
		out.Flush()
	}
	return in.Err()
}

func runProve(keys, digestsPath, outPath string) error {
	if keys == "" || digestsPath == "" || outPath == "" {
		return errors.New("-keys DIR, -digests FILE and -out FILE required")
	}
	var ds []string
	b, err := os.ReadFile(digestsPath)
	if err != nil {
		return err
	}
	if err := json.Unmarshal(b, &ds); err != nil {
		return err
	}
	c := zk.VectorCase{N: len(ds), Digests: ds}
	db, err := c.DigestBytes()
	if err != nil {
		return err
	}
	assign, err := zk.Assignment(db)
	if err != nil {
		return err
	}
	ccs, err := zk.Compile()
	if err != nil {
		return err
	}
	pkRaw, err := os.ReadFile(filepath.Join(keys, "pk.gnark.bin"))
	if err != nil {
		return err
	}
	sum := sha256.Sum256(pkRaw)
	setup, err := os.ReadFile(zk.SetupPath)
	if err != nil {
		return err
	}
	var info zk.SetupInfo
	if err := json.Unmarshal(setup, &info); err != nil {
		return err
	}
	if hex.EncodeToString(sum[:]) != info.PKSha256 {
		return errors.New("proving key does not match setup.json pk_sha256")
	}
	pk := groth16.NewProvingKey(ecc.BN254)
	if _, err := pk.ReadFrom(bytes.NewReader(pkRaw)); err != nil {
		return err
	}
	vk, err := zk.LoadVK(zk.VKPath)
	if err != nil {
		return err
	}
	w, err := frontend.NewWitness(assign, ecc.BN254.ScalarField())
	if err != nil {
		return err
	}
	proof, err := groth16.Prove(ccs, pk, w)
	if err != nil {
		return err
	}
	pub, _ := w.Public()
	if err := groth16.Verify(proof, vk, pub); err != nil {
		return err
	}
	var pb bytes.Buffer
	if _, err := proof.WriteRawTo(&pb); err != nil {
		return err
	}
	pa, err := zk.ProofArk(proof)
	if err != nil {
		return err
	}
	root := assign.Root.(*big.Int)
	vkArk, err := zk.VKArk(vk)
	if err != nil {
		return err
	}
	res := map[string]any{
		"n":                   len(ds),
		"root_fe":             root.String(),
		"proof_gnark_hex":     hex.EncodeToString(pb.Bytes()),
		"proof_ark_hex":       hex.EncodeToString(pa),
		"public_inputs_fr_le": []string{hex.EncodeToString(zk.FrLE(root)), hex.EncodeToString(zk.FrLE(big.NewInt(int64(len(ds)))))},
		"vk_ark_sha256":       hex.EncodeToString(sha256Sum(vkArk)),
	}
	return zk.WriteJSON(outPath, res)
}

func sha256Sum(b []byte) []byte { s := sha256.Sum256(b); return s[:] }

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: zkrbatch verify|prove")
		os.Exit(2)
	}
	fs := flag.NewFlagSet(os.Args[1], flag.ExitOnError)
	vkPath := fs.String("vk", zk.VKPath, "gnark verifying key")
	keys := fs.String("keys", "", "directory OUTSIDE the repo holding the trial proving key")
	digests := fs.String("digests", "", "JSON array of 1..8 hex digests")
	out := fs.String("out", "", "output proof json")
	_ = fs.Parse(os.Args[2:])
	var err error
	switch os.Args[1] {
	case "verify":
		err = runVerify(*vkPath)
	case "prove":
		err = runProve(*keys, *digests, *out)
	default:
		err = fmt.Errorf("unknown command %q", os.Args[1])
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "error:", err)
		os.Exit(1)
	}
}
