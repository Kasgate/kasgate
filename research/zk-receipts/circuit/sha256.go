package zkreceipts

// Bit-level SHA-256 (FIPS 180-4) gadget for gnark R1CS.
//
// No lookup tables, no api.Commit, no range-check gadget: every bit is either a constant or a
// boolean produced by api.ToBinary (which constrains booleanity and recomposition). This keeps the
// R1CS free of gnark's Pedersen-commitment extension, so the resulting Groth16 proof is plain
// BN254 Groth16 and verifies under arkworks / Kaspa OpZkPrecompile tag 0x20.

import (
	"github.com/consensys/gnark/frontend"
)

// word is a 32-bit word as booleans, w[i] has weight 2^i.
type word [32]frontend.Variable

// byteBits is one byte as booleans, b[i] has weight 2^i.
type byteBits [8]frontend.Variable

var sha256K = [64]uint32{
	0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
	0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
	0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
	0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
	0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
	0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
	0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
	0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
}

var sha256IV = [8]uint32{
	0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
}

func constWord(v uint32) word {
	var w word
	for i := 0; i < 32; i++ {
		w[i] = int((v >> uint(i)) & 1)
	}
	return w
}

func constByte(v byte) byteBits {
	var b byteBits
	for i := 0; i < 8; i++ {
		b[i] = int((v >> uint(i)) & 1)
	}
	return b
}

func constBytes(bs []byte) []byteBits {
	out := make([]byteBits, len(bs))
	for i, v := range bs {
		out[i] = constByte(v)
	}
	return out
}

func rotr(w word, n int) word {
	var o word
	for i := 0; i < 32; i++ {
		o[i] = w[(i+n)%32]
	}
	return o
}

func shr(w word, n int) word {
	var o word
	for i := 0; i < 32; i++ {
		if i+n < 32 {
			o[i] = w[i+n]
		} else {
			o[i] = 0
		}
	}
	return o
}

// xor of two booleans: a + b - 2ab (one constraint; constants fold to linear).
func xor(api frontend.API, a, b frontend.Variable) frontend.Variable {
	return api.Sub(api.Add(a, b), api.Mul(2, api.Mul(a, b)))
}

func xor3w(api frontend.API, x, y, z word) word {
	var o word
	for i := 0; i < 32; i++ {
		o[i] = xor(api, xor(api, x[i], y[i]), z[i])
	}
	return o
}

// num returns the word as a field element (linear combination, no constraint).
func num(api frontend.API, w word) frontend.Variable {
	terms := make([]frontend.Variable, 0, 32)
	for i := 0; i < 32; i++ {
		terms = append(terms, api.Mul(w[i], uint64(1)<<uint(i)))
	}
	return api.Add(terms[0], terms[1], terms[2:]...)
}

// low32 decomposes s (known < 2^nbits by construction) and keeps the low 32 bits. The high
// (carry) bits are constrained boolean by ToBinary, so the decomposition is unique.
func low32(api frontend.API, s frontend.Variable, nbits int) word {
	bits := api.ToBinary(s, nbits)
	var o word
	copy(o[:], bits[:32])
	return o
}

func wordFromBytes(b []byteBits) word {
	// big-endian: b[0] is the most significant byte
	var w word
	for j := 0; j < 4; j++ {
		for k := 0; k < 8; k++ {
			w[(3-j)*8+k] = b[j][k]
		}
	}
	return w
}

func compress(api frontend.API, h [8]word, blk []byteBits) [8]word {
	var W [64]word
	for t := 0; t < 16; t++ {
		W[t] = wordFromBytes(blk[4*t : 4*t+4])
	}
	for t := 16; t < 64; t++ {
		s0 := xor3w(api, rotr(W[t-15], 7), rotr(W[t-15], 18), shr(W[t-15], 3))
		s1 := xor3w(api, rotr(W[t-2], 17), rotr(W[t-2], 19), shr(W[t-2], 10))
		// 4 terms < 4*2^32 = 2^34
		W[t] = low32(api, api.Add(num(api, W[t-16]), num(api, s0), num(api, W[t-7]), num(api, s1)), 34)
	}
	a, b, c, d, e, f, g, hh := h[0], h[1], h[2], h[3], h[4], h[5], h[6], h[7]
	for t := 0; t < 64; t++ {
		S1 := xor3w(api, rotr(e, 6), rotr(e, 11), rotr(e, 25))
		var ch, maj word
		for i := 0; i < 32; i++ {
			// ch = (e AND f) XOR (NOT e AND g) = g + e*(f-g)
			ch[i] = api.Add(g[i], api.Mul(e[i], api.Sub(f[i], g[i])))
			// maj = ab + c*(a XOR b) where (a XOR b) = a + b - 2ab; the two parts are disjoint
			ab := api.Mul(a[i], b[i])
			maj[i] = api.Add(ab, api.Mul(c[i], api.Sub(api.Add(a[i], b[i]), api.Mul(2, ab))))
		}
		S0 := xor3w(api, rotr(a, 2), rotr(a, 13), rotr(a, 22))
		t1 := api.Add(num(api, hh), num(api, S1), num(api, ch), sha256K[t], num(api, W[t]))
		hh = g
		g = f
		f = e
		// d + t1: 6 terms < 6*2^32 < 2^35
		e = low32(api, api.Add(num(api, d), t1), 35)
		d = c
		c = b
		b = a
		// t1 + S0 + maj: 7 terms < 7*2^32 < 2^35
		a = low32(api, api.Add(t1, num(api, S0), num(api, maj)), 35)
	}
	vs := [8]word{a, b, c, d, e, f, g, hh}
	var out [8]word
	for i := 0; i < 8; i++ {
		out[i] = low32(api, api.Add(num(api, h[i]), num(api, vs[i])), 33)
	}
	return out
}

// sha256Bits hashes a fixed-length message given as bytes of booleans (or constants) and returns
// the 32-byte digest, byte 0 first (standard SHA-256 output order).
func sha256Bits(api frontend.API, msg []byteBits) [32]byteBits {
	l := len(msg)
	padded := make([]byteBits, 0, l+72)
	padded = append(padded, msg...)
	padded = append(padded, constByte(0x80))
	for len(padded)%64 != 56 {
		padded = append(padded, constByte(0))
	}
	bitLen := uint64(l) * 8
	for i := 7; i >= 0; i-- {
		padded = append(padded, constByte(byte(bitLen>>(uint(i)*8))))
	}
	var h [8]word
	for i := 0; i < 8; i++ {
		h[i] = constWord(sha256IV[i])
	}
	for off := 0; off < len(padded); off += 64 {
		h = compress(api, h, padded[off:off+64])
	}
	var out [32]byteBits
	for i := 0; i < 8; i++ {
		for j := 0; j < 4; j++ {
			for k := 0; k < 8; k++ {
				out[4*i+j][k] = h[i][(3-j)*8+k]
			}
		}
	}
	return out
}
