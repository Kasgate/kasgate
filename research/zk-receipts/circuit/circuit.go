// Package zkreceipts is the Phase 4A PR 8 research trial: a Groth16 (BN254) proof that a public
// batch root commits to N kasgate-receipt-v1 digests, 1 <= N <= 8. See ../README.md.
package zkreceipts

import (
	"crypto/sha256"
	"errors"
	"math/big"

	"github.com/consensys/gnark/frontend"
)

const (
	// MaxN is the number of tree slots (depth 3).
	MaxN = 8
	// RootBits is how many low-order bits of the big-endian SHA-256 batch root are exposed.
	RootBits = 253
)

var (
	SchemeTag     = []byte("kasgate-zk-receipts-v1")
	LeafPrefix    = byte(0x00)
	NodePrefix    = byte(0x01)
	EmptyPreimage = []byte{0x02}
)

// Circuit: public [Root, N] (in this order), private Digests (all 8 slots; slots >= N must be zero).
//
// The Merkle path of every slot is fixed by its index and recomputed in-circuit, so there are no
// free path or direction signals to under-constrain.
type Circuit struct {
	Root    frontend.Variable `gnark:",public"`
	N       frontend.Variable `gnark:",public"`
	Digests [MaxN][32]frontend.Variable
}

func emptyLeaf() [32]byte { return sha256.Sum256(EmptyPreimage) }

func (c *Circuit) Define(api frontend.API) error {
	// One-hot selector over N in 1..8: exactly one eq[k] is 1, which forces N in {1..8}.
	var eq [MaxN + 1]frontend.Variable
	sum := frontend.Variable(0)
	for k := 1; k <= MaxN; k++ {
		eq[k] = api.IsZero(api.Sub(c.N, k))
		sum = api.Add(sum, eq[k])
	}
	api.AssertIsEqual(sum, 1)

	// active[i] = 1 iff i < N
	var active [MaxN]frontend.Variable
	for i := 0; i < MaxN; i++ {
		a := frontend.Variable(0)
		for k := i + 1; k <= MaxN; k++ {
			a = api.Add(a, eq[k])
		}
		active[i] = a
	}

	empty := constBytes(func() []byte { e := emptyLeaf(); return e[:] }())
	level := make([][32]byteBits, MaxN)
	for i := 0; i < MaxN; i++ {
		msg := make([]byteBits, 0, 33)
		msg = append(msg, constByte(LeafPrefix))
		for j := 0; j < 32; j++ {
			// byte range check (8 booleans recomposing to the input)
			bits := api.ToBinary(c.Digests[i][j], 8)
			var bb byteBits
			copy(bb[:], bits)
			msg = append(msg, bb)
			// unused slots carry no data: digest bytes must be 0 when i >= N
			api.AssertIsEqual(api.Mul(api.Sub(1, active[i]), c.Digests[i][j]), 0)
		}
		h := sha256Bits(api, msg)
		for j := 0; j < 32; j++ {
			for k := 0; k < 8; k++ {
				// leaf = active ? h : EMPTY
				level[i][j][k] = api.Add(empty[j][k], api.Mul(active[i], api.Sub(h[j][k], empty[j][k])))
			}
		}
	}
	for len(level) > 1 {
		next := make([][32]byteBits, len(level)/2)
		for i := range next {
			msg := make([]byteBits, 0, 65)
			msg = append(msg, constByte(NodePrefix))
			msg = append(msg, level[2*i][:]...)
			msg = append(msg, level[2*i+1][:]...)
			next[i] = sha256Bits(api, msg)
		}
		level = next
	}

	// u8(N) from the one-hot selector (linear, no new constraints)
	var nByte byteBits
	for b := 0; b < 8; b++ {
		v := frontend.Variable(0)
		for k := 1; k <= MaxN; k++ {
			if (k>>uint(b))&1 == 1 {
				v = api.Add(v, eq[k])
			}
		}
		nByte[b] = v
	}
	msg := constBytes(SchemeTag)
	msg = append(msg, nByte)
	msg = append(msg, level[0][:]...)
	r := sha256Bits(api, msg)

	// Root = big-endian integer of R, low 253 bits. Integer bit p lives in byte 31 - p/8, bit p%8.
	terms := make([]frontend.Variable, 0, RootBits)
	for p := 0; p < RootBits; p++ {
		w := new(big.Int).Lsh(big.NewInt(1), uint(p))
		terms = append(terms, api.Mul(r[31-p/8][p%8], w))
	}
	api.AssertIsEqual(c.Root, api.Add(terms[0], terms[1], terms[2:]...))
	return nil
}

// --- native reference (must match ../zk_receipts.py) ---

func LeafHash(d [32]byte) [32]byte {
	return sha256.Sum256(append([]byte{LeafPrefix}, d[:]...))
}

func NodeHash(l, r [32]byte) [32]byte {
	m := append([]byte{NodePrefix}, l[:]...)
	return sha256.Sum256(append(m, r[:]...))
}

func TreeRoot(digests [][32]byte) ([32]byte, error) {
	n := len(digests)
	if n < 1 || n > MaxN {
		return [32]byte{}, errors.New("N must be in 1..8")
	}
	level := make([][32]byte, MaxN)
	for i := 0; i < MaxN; i++ {
		if i < n {
			level[i] = LeafHash(digests[i])
		} else {
			level[i] = emptyLeaf()
		}
	}
	for len(level) > 1 {
		next := make([][32]byte, len(level)/2)
		for i := range next {
			next[i] = NodeHash(level[2*i], level[2*i+1])
		}
		level = next
	}
	return level[0], nil
}

func BatchRoot(digests [][32]byte) ([32]byte, error) {
	t, err := TreeRoot(digests)
	if err != nil {
		return t, err
	}
	m := append(append(append([]byte{}, SchemeTag...), byte(len(digests))), t[:]...)
	return sha256.Sum256(m), nil
}

func RootField(r [32]byte) *big.Int {
	v := new(big.Int).SetBytes(r[:])
	mask := new(big.Int).Sub(new(big.Int).Lsh(big.NewInt(1), RootBits), big.NewInt(1))
	return v.And(v, mask)
}

// Assignment builds a full witness for the given digests (1..8).
func Assignment(digests [][32]byte) (*Circuit, error) {
	r, err := BatchRoot(digests)
	if err != nil {
		return nil, err
	}
	a := &Circuit{Root: RootField(r), N: len(digests)}
	for i := 0; i < MaxN; i++ {
		for j := 0; j < 32; j++ {
			if i < len(digests) {
				a.Digests[i][j] = int(digests[i][j])
			} else {
				a.Digests[i][j] = 0
			}
		}
	}
	return a, nil
}
