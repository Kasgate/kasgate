package zkreceipts

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"math/big"
	"os"
	"path/filepath"
	"sync"
	"testing"

	"github.com/consensys/gnark-crypto/ecc"
	"github.com/consensys/gnark-crypto/ecc/bn254/fr"
	"github.com/consensys/gnark/backend/groth16"
	groth16bn254 "github.com/consensys/gnark/backend/groth16/bn254"
	"github.com/consensys/gnark/constraint"
	"github.com/consensys/gnark/frontend"
	"github.com/consensys/gnark/test"
)

var caseNames = []string{"n1_onchain", "n2_fixtures", "n8_mixed"}

func mustVectors(t *testing.T) *Vectors {
	t.Helper()
	v, err := LoadVectors(VectorsPath)
	if err != nil {
		t.Fatal(err)
	}
	return v
}

func mustDigests(t *testing.T, c VectorCase) [][32]byte {
	t.Helper()
	d, err := c.DigestBytes()
	if err != nil {
		t.Fatal(err)
	}
	return d
}

func mustSetup(t *testing.T) SetupInfo {
	t.Helper()
	b, err := os.ReadFile(SetupPath)
	if err != nil {
		t.Fatal(err)
	}
	var s SetupInfo
	if err := json.Unmarshal(b, &s); err != nil {
		t.Fatal(err)
	}
	return s
}

// Native Go reference == Python reference (vectors.json) == committed proof files.
func TestNativeRootMatchesPythonVectors(t *testing.T) {
	v := mustVectors(t)
	e := emptyLeaf()
	if hex.EncodeToString(e[:]) != v.EmptyLeaf {
		t.Fatal("empty leaf differs")
	}
	for _, name := range caseNames {
		c := v.Cases[name]
		ds := mustDigests(t, c)
		r, err := BatchRoot(ds)
		if err != nil {
			t.Fatal(err)
		}
		if hex.EncodeToString(r[:]) != c.BatchRoot || RootField(r).String() != c.RootFE {
			t.Fatalf("%s: root mismatch", name)
		}
		if hex.EncodeToString(FrLE(RootField(r))) != c.PublicFr[0] || hex.EncodeToString(FrLE(big.NewInt(int64(c.N)))) != c.PublicFr[1] {
			t.Fatalf("%s: Fr LE encoding mismatch", name)
		}
	}
	if _, err := BatchRoot(nil); err == nil {
		t.Fatal("N=0 accepted natively")
	}
	if _, err := BatchRoot(make([][32]byte, 9)); err == nil {
		t.Fatal("N=9 accepted natively")
	}
}

// The in-circuit SHA-256 gadget matches crypto/sha256 on the three message lengths the circuit uses.
func TestCircuitSolvesValidBatches(t *testing.T) {
	v := mustVectors(t)
	for _, name := range caseNames {
		a, err := Assignment(mustDigests(t, v.Cases[name]))
		if err != nil {
			t.Fatal(err)
		}
		if err := test.IsSolved(&Circuit{}, a, ecc.BN254.ScalarField()); err != nil {
			t.Fatalf("%s: %v", name, err)
		}
	}
}

func TestCircuitRejectsBadWitnesses(t *testing.T) {
	v := mustVectors(t)
	ds := mustDigests(t, v.Cases["n2_fixtures"])
	base := func() *Circuit { a, _ := Assignment(ds); return a }
	r := RootField(func() [32]byte { x, _ := BatchRoot(ds); return x }())
	cases := map[string]func(a *Circuit){
		"tampered root":             func(a *Circuit) { a.Root = new(big.Int).Add(r, big.NewInt(1)) },
		"root with top bits set":    func(a *Circuit) { a.Root = new(big.Int).Add(r, new(big.Int).Lsh(big.NewInt(1), 253)) },
		"wrong N (3, same digests)": func(a *Circuit) { a.N = 3 },
		"wrong N (1, same digests)": func(a *Circuit) { a.N = 1 },
		"N = 0":                     func(a *Circuit) { a.N = 0 },
		"N = 9":                     func(a *Circuit) { a.N = 9 },
		"N = r-1":                   func(a *Circuit) { a.N = new(big.Int).Sub(fr.Modulus(), big.NewInt(1)) },
		"data in unused slot":       func(a *Circuit) { a.Digests[5][0] = 1 },
		"digest byte = 256":         func(a *Circuit) { a.Digests[0][0] = 256 },
		"digest altered":            func(a *Circuit) { a.Digests[1][31] = (int(ds[1][31]) + 1) % 256 },
	}
	for name, mut := range cases {
		a := base()
		mut(a)
		err := test.IsSolved(&Circuit{}, a, ecc.BN254.ScalarField())
		if err == nil {
			t.Errorf("%s: circuit accepted a bad witness", name)
		} else {
			t.Logf("%s: rejected (%.90s)", name, err.Error())
		}
	}
	// N range with consistent roots: N = 9 has no valid root at all, N=0 neither (one-hot sum).
	if err := test.IsSolved(&Circuit{}, base(), ecc.BN254.ScalarField()); err != nil {
		t.Fatal("baseline must solve")
	}
}

var (
	ccsOnce sync.Once
	ccsSys  constraint.ConstraintSystem
	ccsNb   int
	ccsHash string
	ccsErr  error
)

func compiled(t *testing.T) constraint.ConstraintSystem {
	t.Helper()
	ccsOnce.Do(func() {
		ccs, err := Compile()
		if err != nil {
			ccsErr = err
			return
		}
		ccsSys = ccs
		ccsNb = ccs.GetNbConstraints()
		ccsHash, ccsErr = R1CSDigest(ccs)
		if ccs.GetNbPublicVariables() != 3 { // one-wire + Root + N
			ccsErr = os.ErrInvalid
		}
	})
	if ccsErr != nil {
		t.Fatal(ccsErr)
	}
	return ccsSys
}

// Same checks on the compiled R1CS (the system the Groth16 keys were made for), not only the test engine.
func TestR1CSSolver(t *testing.T) {
	ccs := compiled(t)
	v := mustVectors(t)
	for _, name := range caseNames {
		a, _ := Assignment(mustDigests(t, v.Cases[name]))
		w, err := frontend.NewWitness(a, ecc.BN254.ScalarField())
		if err != nil {
			t.Fatal(err)
		}
		if err := ccs.IsSolved(w); err != nil {
			t.Fatalf("%s: %v", name, err)
		}
	}
	ds := mustDigests(t, v.Cases["n2_fixtures"])
	bad := []func(a *Circuit){
		func(a *Circuit) { a.Root = new(big.Int).Add(a.Root.(*big.Int), big.NewInt(1)) },
		func(a *Circuit) { a.N = 9 },
		func(a *Circuit) { a.N = 0 },
		func(a *Circuit) { a.N = 3 },
		func(a *Circuit) { a.Digests[7][3] = 9 },
	}
	for i, mut := range bad {
		a, _ := Assignment(ds)
		mut(a)
		w, err := frontend.NewWitness(a, ecc.BN254.ScalarField())
		if err != nil {
			t.Fatal(err)
		}
		if err := ccs.IsSolved(w); err == nil {
			t.Fatalf("bad witness %d solved the R1CS", i)
		}
	}
}

// The committed VK belongs to this exact circuit: constraint count and R1CS hash are pinned in setup.json.
func TestCircuitPinnedBySetup(t *testing.T) {
	compiled(t)
	s := mustSetup(t)
	if ccsNb != s.Constraints || ccsHash != s.R1CSSha256 {
		t.Fatalf("circuit changed: constraints %d (pinned %d), r1cs %s (pinned %s); rerun setup", ccsNb, s.Constraints, ccsHash, s.R1CSSha256)
	}
	vkb, _ := os.ReadFile(VKPath)
	if h := sha256.Sum256(vkb); hex.EncodeToString(h[:]) != s.VKSha256 {
		t.Fatal("vk.gnark.bin does not match setup.json")
	}
}

func loadVKArk(t *testing.T) []byte {
	b, err := os.ReadFile(VKArkPath)
	if err != nil {
		t.Fatal(err)
	}
	out, err := hex.DecodeString(string(bytes.TrimSpace(b)))
	if err != nil {
		t.Fatal(err)
	}
	return out
}

func verifyWith(t *testing.T, vk groth16.VerifyingKey, proof groth16.Proof, root *big.Int, n *big.Int) error {
	t.Helper()
	pub, err := PublicWitness(root, n)
	if err != nil {
		return err
	}
	return groth16.Verify(proof, vk, pub)
}

// Offline verifier: committed proofs verify against the committed VK; every tamper fails.
func TestOfflineVerifier(t *testing.T) {
	vk, err := LoadVK(VKPath)
	if err != nil {
		t.Fatal(err)
	}
	vkArk, err := VKArk(vk)
	if err != nil {
		t.Fatal(err) // also rejects any gnark commitment extension
	}
	if !bytes.Equal(vkArk, loadVKArk(t)) || len(vkArk) != 328 {
		t.Fatal("vk.ark.hex is not the arkworks encoding of vk.gnark.bin")
	}
	proofs := map[string]groth16.Proof{}
	files := map[string]*ProofFile{}
	for _, name := range caseNames {
		pf, err := LoadProofFile(filepath.Join(ProofsDir, name+".json"))
		if err != nil {
			t.Fatal(err)
		}
		p, err := pf.GnarkProof()
		if err != nil {
			t.Fatal(err)
		}
		pa, err := ProofArk(p)
		if err != nil || hex.EncodeToString(pa) != pf.ProofArk || len(pa) != 128 {
			t.Fatalf("%s: proof_ark_hex mismatch", name)
		}
		proofs[name], files[name] = p, pf
		root, _ := new(big.Int).SetString(pf.RootFE, 10)
		n := big.NewInt(int64(pf.N))
		if err := verifyWith(t, vk, p, root, n); err != nil {
			t.Fatalf("%s: valid proof rejected: %v", name, err)
		}
		if err := verifyWith(t, vk, p, new(big.Int).Add(root, big.NewInt(1)), n); err == nil {
			t.Fatalf("%s: tampered root accepted", name)
		}
		if err := verifyWith(t, vk, p, new(big.Int).Xor(root, big.NewInt(1<<40)), n); err == nil {
			t.Fatalf("%s: tampered root (bit flip) accepted", name)
		}
		for _, bad := range []int64{0, 9, int64(pf.N) + 1, int64(pf.N) - 1} {
			if bad == int64(pf.N) {
				continue
			}
			if err := verifyWith(t, vk, p, root, big.NewInt(bad)); err == nil {
				t.Fatalf("%s: wrong N=%d accepted", name, bad)
			}
		}
	}
	// a proof for one batch does not verify for another batch's public inputs
	other := files["n8_mixed"]
	oroot, _ := new(big.Int).SetString(other.RootFE, 10)
	if err := verifyWith(t, vk, proofs["n2_fixtures"], oroot, big.NewInt(int64(other.N))); err == nil {
		t.Fatal("proof transplanted to another batch accepted")
	}
	// tampered proof: perturb each group element (stays on curve, so this is a real verification failure)
	p := proofs["n2_fixtures"].(*groth16bn254.Proof)
	pf := files["n2_fixtures"]
	root, _ := new(big.Int).SetString(pf.RootFE, 10)
	for i := 0; i < 3; i++ {
		q := *p
		switch i {
		case 0:
			q.Ar.Add(&q.Ar, &q.Krs)
		case 1:
			q.Bs.Double(&q.Bs)
		case 2:
			q.Krs.Neg(&q.Krs)
		}
		if err := verifyWith(t, vk, &q, root, big.NewInt(int64(pf.N))); err == nil {
			t.Fatalf("tampered proof element %d accepted", i)
		}
	}
	// tampered serialized proof bytes either fail to decode or fail to verify
	raw, _ := hex.DecodeString(pf.ProofGnark)
	for _, pos := range []int{5, 40, 90, 120} {
		b := append([]byte{}, raw...)
		b[pos] ^= 0x04
		q := groth16.NewProof(ecc.BN254)
		if _, err := q.ReadFrom(bytes.NewReader(b)); err != nil {
			continue
		}
		if err := verifyWith(t, vk, q, root, big.NewInt(int64(pf.N))); err == nil {
			t.Fatalf("byte-tampered proof (pos %d) accepted", pos)
		}
	}
}

// arkworks encoding sanity: flag bits only in the top two bits of the last byte, x little-endian.
func TestArkEncodingShape(t *testing.T) {
	vk, err := LoadVK(VKPath)
	if err != nil {
		t.Fatal(err)
	}
	v := vk.(*groth16bn254.VerifyingKey)
	a := G1Ark(v.G1.Alpha)
	be := v.G1.Alpha.X.Bytes()
	for i := 0; i < 31; i++ {
		if a[i] != be[31-i] {
			t.Fatal("G1 x not little-endian")
		}
	}
	if a[31]&0x3f != be[0] {
		t.Fatal("G1 top byte")
	}
	k := v.G1.K
	if len(k) != 3 {
		t.Fatalf("expected 3 gamma_abc points (1 + 2 public inputs), got %d", len(k))
	}
}
