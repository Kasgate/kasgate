package zkreceipts

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"math/big"
	"os"
	"path/filepath"

	"github.com/consensys/gnark-crypto/ecc"
	"github.com/consensys/gnark/backend/groth16"
	"github.com/consensys/gnark/backend/witness"
	"github.com/consensys/gnark/constraint"
	"github.com/consensys/gnark/frontend"
	"github.com/consensys/gnark/frontend/cs/r1cs"
)

// Paths relative to research/zk-receipts/circuit.
const (
	VectorsPath  = "../vectors.json"
	ArtifactsDir = "../artifacts"
	SetupPath    = "../artifacts/setup.json"
	VKPath       = "../artifacts/vk.gnark.bin"
	VKArkPath    = "../artifacts/vk.ark.hex"
	ProofsDir    = "../artifacts/proofs"
)

type VectorCase struct {
	N         int      `json:"n"`
	Digests   []string `json:"digests"`
	BatchRoot string   `json:"batch_root"`
	RootFE    string   `json:"root_fe"`
	PublicFr  []string `json:"public_inputs_fr_le"`
}

type Vectors struct {
	EmptyLeaf string                `json:"empty_leaf"`
	Cases     map[string]VectorCase `json:"cases"`
}

type SetupInfo struct {
	Note         string   `json:"note"`
	Gnark        string   `json:"gnark"`
	GnarkCrypto  string   `json:"gnark_crypto"`
	Go           string   `json:"go"`
	Curve        string   `json:"curve"`
	Constraints  int      `json:"constraints"`
	PublicInputs []string `json:"public_inputs"`
	R1CSSha256   string   `json:"r1cs_sha256"`
	PKSha256     string   `json:"pk_sha256"`
	PKBytes      int64    `json:"pk_bytes"`
	VKSha256     string   `json:"vk_gnark_sha256"`
	VKArkSha256  string   `json:"vk_ark_sha256"`
	VKArkBytes   int      `json:"vk_ark_bytes"`
}

type ProofFile struct {
	Case       string   `json:"case"`
	N          int      `json:"n"`
	BatchRoot  string   `json:"batch_root"`
	RootFE     string   `json:"root_fe"`
	PublicFrLE []string `json:"public_inputs_fr_le"`
	ProofGnark string   `json:"proof_gnark_hex"`
	ProofArk   string   `json:"proof_ark_hex"`
	VKArkSha   string   `json:"vk_ark_sha256"`
}

func LoadVectors(path string) (*Vectors, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var v Vectors
	return &v, json.Unmarshal(b, &v)
}

func (c VectorCase) DigestBytes() ([][32]byte, error) {
	out := make([][32]byte, len(c.Digests))
	for i, h := range c.Digests {
		b, err := hex.DecodeString(h)
		if err != nil || len(b) != 32 {
			return nil, fmt.Errorf("bad digest %d", i)
		}
		copy(out[i][:], b)
	}
	return out, nil
}

func Compile() (constraint.ConstraintSystem, error) {
	return frontend.Compile(ecc.BN254.ScalarField(), r1cs.NewBuilder, &Circuit{})
}

func R1CSDigest(ccs constraint.ConstraintSystem) (string, error) {
	var buf bytes.Buffer
	if _, err := ccs.WriteTo(&buf); err != nil {
		return "", err
	}
	s := sha256.Sum256(buf.Bytes())
	return hex.EncodeToString(s[:]), nil
}

func LoadVK(path string) (groth16.VerifyingKey, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	vk := groth16.NewVerifyingKey(ecc.BN254)
	if _, err := vk.ReadFrom(bytes.NewReader(b)); err != nil {
		return nil, err
	}
	return vk, nil
}

func LoadProofFile(path string) (*ProofFile, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var p ProofFile
	return &p, json.Unmarshal(b, &p)
}

func (p *ProofFile) GnarkProof() (groth16.Proof, error) {
	b, err := hex.DecodeString(p.ProofGnark)
	if err != nil {
		return nil, err
	}
	pr := groth16.NewProof(ecc.BN254)
	if _, err := pr.ReadFrom(bytes.NewReader(b)); err != nil {
		return nil, err
	}
	return pr, nil
}

// PublicWitness builds the public witness [Root, N]. Values are taken as given (no range
// checks), so tests can feed out-of-range N or a tampered root to the verifier.
func PublicWitness(root *big.Int, n *big.Int) (witness.Witness, error) {
	return frontend.NewWitness(&Circuit{Root: root, N: n}, ecc.BN254.ScalarField(), frontend.PublicOnly())
}

func WriteJSON(path string, v any) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	b, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, append(b, '\n'), 0o644)
}
