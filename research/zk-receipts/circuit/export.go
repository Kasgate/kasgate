package zkreceipts

// Conversion from gnark's BN254 Groth16 objects to the arkworks "compressed" encoding that
// rusty-kaspa's OpZkPrecompile (tag 0x20) deserializes (crypto/txscript/src/zk_precompiles/groth16).
//
// arkworks short-Weierstrass compressed point:
//   x serialized little-endian (Fq: 32 bytes; Fq2: c0 then c1, 32 bytes each),
//   flags in the two top bits of the LAST byte: 0x80 = y is the "negative" root (y > -y),
//   0x40 = point at infinity. Fq2 ordering compares c1 first, then c0.
// VerifyingKey: alpha_g1 | beta_g2 | gamma_g2 | delta_g2 | u64 LE len(gamma_abc_g1) | gamma_abc_g1...
// Proof:        a (G1) | b (G2) | c (G1)  = 128 bytes.
// Public input: Fr canonical little-endian, exactly 32 bytes.

import (
	"bytes"
	"encoding/binary"
	"errors"
	"math/big"

	"github.com/consensys/gnark-crypto/ecc/bn254"
	"github.com/consensys/gnark-crypto/ecc/bn254/fp"
	"github.com/consensys/gnark/backend/groth16"
	groth16bn254 "github.com/consensys/gnark/backend/groth16/bn254"
)

func leFp(e fp.Element) []byte {
	be := e.Bytes()
	out := make([]byte, 32)
	for i := 0; i < 32; i++ {
		out[i] = be[31-i]
	}
	return out
}

func G1Ark(p bn254.G1Affine) []byte {
	if p.IsInfinity() {
		out := make([]byte, 32)
		out[31] |= 0x40
		return out
	}
	out := leFp(p.X)
	var neg fp.Element
	neg.Neg(&p.Y)
	if p.Y.Cmp(&neg) > 0 {
		out[31] |= 0x80
	}
	return out
}

func G2Ark(p bn254.G2Affine) []byte {
	if p.IsInfinity() {
		out := make([]byte, 64)
		out[63] |= 0x40
		return out
	}
	out := append(leFp(p.X.A0), leFp(p.X.A1)...)
	var n0, n1 fp.Element
	n0.Neg(&p.Y.A0)
	n1.Neg(&p.Y.A1)
	c := p.Y.A1.Cmp(&n1)
	if c == 0 {
		c = p.Y.A0.Cmp(&n0)
	}
	if c > 0 {
		out[63] |= 0x80
	}
	return out
}

func vkBN(vk groth16.VerifyingKey) (*groth16bn254.VerifyingKey, error) {
	v, ok := vk.(*groth16bn254.VerifyingKey)
	if !ok {
		return nil, errors.New("not a BN254 verifying key")
	}
	if len(v.CommitmentKeys) != 0 || len(v.PublicAndCommitmentCommitted) != 0 {
		return nil, errors.New("verifying key uses gnark commitments; not plain Groth16")
	}
	return v, nil
}

func VKArk(vk groth16.VerifyingKey) ([]byte, error) {
	v, err := vkBN(vk)
	if err != nil {
		return nil, err
	}
	var buf bytes.Buffer
	buf.Write(G1Ark(v.G1.Alpha))
	buf.Write(G2Ark(v.G2.Beta))
	buf.Write(G2Ark(v.G2.Gamma))
	buf.Write(G2Ark(v.G2.Delta))
	var n [8]byte
	binary.LittleEndian.PutUint64(n[:], uint64(len(v.G1.K)))
	buf.Write(n[:])
	for _, k := range v.G1.K {
		buf.Write(G1Ark(k))
	}
	return buf.Bytes(), nil
}

func ProofArk(p groth16.Proof) ([]byte, error) {
	q, ok := p.(*groth16bn254.Proof)
	if !ok {
		return nil, errors.New("not a BN254 proof")
	}
	if len(q.Commitments) != 0 {
		return nil, errors.New("proof carries gnark commitments; not plain Groth16")
	}
	out := append(G1Ark(q.Ar), G2Ark(q.Bs)...)
	return append(out, G1Ark(q.Krs)...), nil
}

func FrLE(v *big.Int) []byte {
	be := make([]byte, 32)
	v.FillBytes(be)
	out := make([]byte, 32)
	for i := 0; i < 32; i++ {
		out[i] = be[31-i]
	}
	return out
}
