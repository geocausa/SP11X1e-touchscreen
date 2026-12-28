// SPDX-License-Identifier: GPL-2.0
#include <linux/bitops.h>
#include <linux/limits.h>
#include <linux/math.h>
#include <linux/math64.h>
#include <linux/string.h>

#include "g6ts_pen_filter.h"

#define G6TS_F32_SIGN		0x80000000U
#define G6TS_F32_INF		0x7f800000U
#define G6TS_F32_NAN		0x7fc00000U
#define G6TS_F32_HIDDEN		BIT(23)
#define G6TS_F32_FRAC		(G6TS_F32_HIDDEN - 1)

#define G6TS_F64_SIGN		BIT_ULL(63)
#define G6TS_F64_INF		0x7ff0000000000000ULL
#define G6TS_F64_NAN		0x7ff8000000000000ULL
#define G6TS_F64_HIDDEN		BIT_ULL(52)
#define G6TS_F64_FRAC		(G6TS_F64_HIDDEN - 1)

#define F32_ZERO		0x00000000U
#define F32_0_001		0x3a83126fU
#define F32_0_01		0x3c23d70aU
#define F32_0_1			0x3dcccccdU
#define F32_0_2			0x3e4ccccdU
#define F32_0_5			0x3f000000U
#define F32_0_6			0x3f19999aU
#define F32_0_8			0x3f4ccccdU
#define F32_0_9			0x3f666666U
#define F32_1_0			0x3f800000U
#define F32_3_0			0x40400000U
#define F32_3_75		0x40700000U
#define F32_6_0			0x40c00000U
#define F32_32_0		0x42000000U
#define F32_100_0		0x42c80000U

#define F64_ZERO		0x0000000000000000ULL
#define F64_0_02		0x3f947ae147ae147bULL
#define F64_0_04		0x3fa47ae147ae147bULL
#define F64_0_1			0x3fb999999999999aULL
#define F64_0_2			0x3fc999999999999aULL
#define F64_0_4			0x3fd999999999999aULL
#define F64_0_5			0x3fe0000000000000ULL
#define F64_0_8			0x3fe999999999999aULL
#define F64_1_0			0x3ff0000000000000ULL
#define F64_10_0		0x4024000000000000ULL
#define F64_200_0		0x4069000000000000ULL
#define F64_36000_0		0x40e1940000000000ULL
#define F64_65535_0		0x40efffe000000000ULL

#define G6TS_ANGLE_WRAP_THRESH	20000
#define G6TS_ANGLE_FULL_TURN	36000

/* --- Pure-integer IEEE-754 binary32 / binary64 arithmetic --- */

static int u128_fls(unsigned __int128 v)
{
	u64 hi = (u64)(v >> 64);

	if (hi)
		return 64 + fls64(hi);
	return fls64((u64)v);
}

static unsigned __int128 u128_round_shift(unsigned __int128 v, int shift)
{
	unsigned __int128 half, whole, rem;

	if (shift <= 0)
		return v << -shift;
	if (shift >= 128)
		return 0;
	half = (unsigned __int128)1 << (shift - 1);
	whole = v >> shift;
	rem = v & ((half << 1) - 1);
	return whole + (rem > half || (rem == half && (whole & 1)));
}

static unsigned __int128 u128_shift_sticky(unsigned __int128 v, int shift)
{
	unsigned __int128 mask;

	if (shift <= 0)
		return v;
	if (shift >= 128)
		return v ? 1 : 0;
	mask = ((unsigned __int128)1 << shift) - 1;
	return (v >> shift) | ((v & mask) ? 1 : 0);
}

static u32 f32_pack(u32 sign, unsigned __int128 sig, int power)
{
	int bits = u128_fls(sig);
	int shift, exp;
	u32 rounded;

	if (!bits)
		return sign;
	shift = bits - 24;
	if (power + shift < -149)
		shift = -149 - power;
	rounded = (u32)u128_round_shift(sig, shift);
	exp = power + shift + 150;
	if (rounded == (G6TS_F32_HIDDEN << 1)) {
		exp++;
		rounded >>= 1;
	}
	if (exp >= 255)
		return sign | G6TS_F32_INF;
	if (rounded < G6TS_F32_HIDDEN)
		return sign | rounded;
	return sign | ((u32)exp << 23) | (rounded & G6TS_F32_FRAC);
}

static u64 f64_pack(u64 sign, unsigned __int128 sig, int power)
{
	int bits = u128_fls(sig);
	int shift, exp;
	u64 rounded;

	if (!bits)
		return sign;
	shift = bits - 53;
	if (power + shift < -1074)
		shift = -1074 - power;
	rounded = (u64)u128_round_shift(sig, shift);
	exp = power + shift + 1075;
	if (rounded == (G6TS_F64_HIDDEN << 1)) {
		exp++;
		rounded >>= 1;
	}
	if (exp >= 2047)
		return sign | G6TS_F64_INF;
	if (rounded < G6TS_F64_HIDDEN)
		return sign | rounded;
	return sign | ((u64)exp << 52) | (rounded & G6TS_F64_FRAC);
}

static void f32_unpack(u32 bits, u32 *sig, int *power)
{
	int exp = (bits & G6TS_F32_INF) >> 23;

	*sig = (bits & G6TS_F32_FRAC) | (exp ? G6TS_F32_HIDDEN : 0);
	*power = (exp ? exp : 1) - 150;
}

static void f64_unpack(u64 bits, u64 *sig, int *power)
{
	int exp = (int)((bits & G6TS_F64_INF) >> 52);

	*sig = (bits & G6TS_F64_FRAC) | (exp ? G6TS_F64_HIDDEN : 0);
	*power = (exp ? exp : 1) - 1075;
}

static u32 f32_from_u32(u32 v)
{
	return v ? f32_pack(0, v, 0) : F32_ZERO;
}

static u32 f32_from_s32(s32 v)
{
	if (v < 0)
		return f32_pack(G6TS_F32_SIGN, (u32)(-(s64)v), 0);
	return f32_from_u32((u32)v);
}

static u64 f64_from_u32(u32 v)
{
	return v ? f64_pack(0, v, 0) : F64_ZERO;
}

static u64 f64_from_s32(s32 v)
{
	if (v < 0)
		return f64_pack(G6TS_F64_SIGN, (u32)(-(s64)v), 0);
	return f64_from_u32((u32)v);
}

static u64 f32_to_f64(u32 bits)
{
	u64 sign = (bits & G6TS_F32_SIGN) ? G6TS_F64_SIGN : 0;
	u32 mag = bits & ~G6TS_F32_SIGN;
	u32 sig;
	int power;

	if (!mag)
		return sign;
	if (mag > G6TS_F32_INF)
		return G6TS_F64_NAN;
	if (mag == G6TS_F32_INF)
		return sign | G6TS_F64_INF;
	f32_unpack(mag, &sig, &power);
	return f64_pack(sign, sig, power);
}

static u32 f64_to_f32(u64 bits)
{
	u32 sign = (bits & G6TS_F64_SIGN) ? G6TS_F32_SIGN : 0;
	u64 mag = bits & ~G6TS_F64_SIGN;
	u64 sig;
	int power;

	if (!mag)
		return sign;
	if (mag > G6TS_F64_INF)
		return G6TS_F32_NAN;
	if (mag == G6TS_F64_INF)
		return sign | G6TS_F32_INF;
	f64_unpack(mag, &sig, &power);
	return f32_pack(sign, sig, power);
}

static s32 f32_to_s32_trunc(u32 bits)
{
	bool neg = !!(bits & G6TS_F32_SIGN);
	u32 mag = bits & ~G6TS_F32_SIGN;
	u32 sig;
	int power;
	u64 val;

	if (!mag || mag > G6TS_F32_INF)
		return 0;
	if (mag == G6TS_F32_INF)
		return neg ? S32_MIN : S32_MAX;
	f32_unpack(mag, &sig, &power);
	if (power >= 32)
		return neg ? S32_MIN : S32_MAX;
	if (power < -32)
		return 0;
	val = power >= 0 ? ((u64)sig << power) : ((u64)sig >> -power);
	if (neg)
		return val >= (u64)S32_MAX + 1 ? S32_MIN : -(s32)val;
	return val >= (u64)S32_MAX ? S32_MAX : (s32)val;
}

static u32 f32_to_u32_trunc(u32 bits)
{
	u32 sig;
	int power;
	u64 val;

	if ((bits & G6TS_F32_SIGN) || !bits || bits > G6TS_F32_INF)
		return 0;
	if (bits == G6TS_F32_INF)
		return U32_MAX;
	f32_unpack(bits, &sig, &power);
	if (power >= 32)
		return U32_MAX;
	if (power < -32)
		return 0;
	val = power >= 0 ? ((u64)sig << power) : ((u64)sig >> -power);
	return val > U32_MAX ? U32_MAX : (u32)val;
}

static s32 f64_to_s32_trunc(u64 bits)
{
	bool neg = !!(bits & G6TS_F64_SIGN);
	u64 mag = bits & ~G6TS_F64_SIGN;
	u64 sig, val;
	int power;

	if (!mag || mag > G6TS_F64_INF)
		return 0;
	if (mag == G6TS_F64_INF)
		return neg ? S32_MIN : S32_MAX;
	f64_unpack(mag, &sig, &power);
	if (power >= 32)
		return neg ? S32_MIN : S32_MAX;
	if (power < -63)
		return 0;
	val = power >= 0 ? (sig << power) : (sig >> -power);
	if (neg)
		return val >= (u64)S32_MAX + 1 ? S32_MIN : -(s32)val;
	return val >= (u64)S32_MAX ? S32_MAX : (s32)val;
}

static u32 f64_to_u32_trunc(u64 bits)
{
	u64 sig, val;
	int power;

	if ((bits & G6TS_F64_SIGN) || !bits || bits > G6TS_F64_INF)
		return 0;
	if (bits == G6TS_F64_INF)
		return U32_MAX;
	f64_unpack(bits, &sig, &power);
	if (power >= 32)
		return U32_MAX;
	if (power < -63)
		return 0;
	val = power >= 0 ? (sig << power) : (sig >> -power);
	return val > U32_MAX ? U32_MAX : (u32)val;
}

static int f32_cmp(u32 a, u32 b)
{
	u32 ma = a & ~G6TS_F32_SIGN;
	u32 mb = b & ~G6TS_F32_SIGN;

	if (ma == 0 && mb == 0)
		return 0;
	if ((a & G6TS_F32_SIGN) != (b & G6TS_F32_SIGN))
		return (a & G6TS_F32_SIGN) ? -1 : 1;
	if (ma == mb)
		return 0;
	if (a & G6TS_F32_SIGN)
		return ma > mb ? -1 : 1;
	return ma > mb ? 1 : -1;
}

static int f64_cmp(u64 a, u64 b)
{
	u64 ma = a & ~G6TS_F64_SIGN;
	u64 mb = b & ~G6TS_F64_SIGN;

	if (ma == 0 && mb == 0)
		return 0;
	if ((a & G6TS_F64_SIGN) != (b & G6TS_F64_SIGN))
		return (a & G6TS_F64_SIGN) ? -1 : 1;
	if (ma == mb)
		return 0;
	if (a & G6TS_F64_SIGN)
		return ma > mb ? -1 : 1;
	return ma > mb ? 1 : -1;
}

static u32 f32_add_signed(u32 sa, unsigned __int128 siga, int pa,
			  u32 sb, unsigned __int128 sigb, int pb)
{
	int diff;

	if (!siga)
		return sigb ? f32_pack(sb, sigb, pb) : F32_ZERO;
	if (!sigb)
		return f32_pack(sa, siga, pa);

	if (pa < pb) {
		u32 ts = sa;
		unsigned __int128 tv = siga;
		int tp = pa;

		sa = sb;
		siga = sigb;
		pa = pb;
		sb = ts;
		sigb = tv;
		pb = tp;
	}
	diff = pa - pb;
	if (diff > 60) {
		siga <<= 4;
		pa -= 4;
		sigb = u128_shift_sticky(sigb, diff - 4);
	} else {
		siga <<= diff;
		pa = pb;
	}
	if (sa == sb)
		return f32_pack(sa, siga + sigb, pa);
	if (siga == sigb)
		return F32_ZERO;
	if (siga > sigb)
		return f32_pack(sa, siga - sigb, pa);
	return f32_pack(sb, sigb - siga, pa);
}

static u64 f64_add_signed(u64 sa, unsigned __int128 siga, int pa,
			  u64 sb, unsigned __int128 sigb, int pb)
{
	int ba, bb, lead_a, lead_b, shift, target;

	if (!siga)
		return sigb ? f64_pack(sb, sigb, pb) : F64_ZERO;
	if (!sigb)
		return f64_pack(sa, siga, pa);

	ba = u128_fls(siga);
	bb = u128_fls(sigb);
	lead_a = pa + ba;
	lead_b = pb + bb;
	if (lead_a < lead_b) {
		u64 ts = sa;
		unsigned __int128 tv = siga;
		int tp = pa, tb = ba;

		sa = sb;
		siga = sigb;
		pa = pb;
		ba = bb;
		sb = ts;
		sigb = tv;
		pb = tp;
		bb = tb;
		lead_a = pa + ba;
	}

	/* Place leading bit of A near bit 120 so exact alignment keeps >= 60 guard bits. */
	target = lead_a - 120;
	shift = pa - target;
	if (shift >= 0)
		siga <<= shift;
	else
		siga = u128_shift_sticky(siga, -shift);

	shift = pb - target;
	if (shift >= 0)
		sigb <<= shift;
	else
		sigb = u128_shift_sticky(sigb, -shift);

	if (sa == sb)
		return f64_pack(sa, siga + sigb, target);
	if (siga == sigb)
		return F64_ZERO;
	if (siga > sigb)
		return f64_pack(sa, siga - sigb, target);
	return f64_pack(sb, sigb - siga, target);
}

static u32 f32_add(u32 a, u32 b)
{
	u32 ma = a & ~G6TS_F32_SIGN, mb = b & ~G6TS_F32_SIGN;
	u32 siga, sigb;
	int pa, pb;

	if (ma > G6TS_F32_INF || mb > G6TS_F32_INF)
		return G6TS_F32_NAN;
	if (ma == G6TS_F32_INF)
		return (mb == G6TS_F32_INF && a != b) ? G6TS_F32_NAN : a;
	if (mb == G6TS_F32_INF)
		return b;
	f32_unpack(ma, &siga, &pa);
	f32_unpack(mb, &sigb, &pb);
	return f32_add_signed(a & G6TS_F32_SIGN, siga, pa,
			      b & G6TS_F32_SIGN, sigb, pb);
}

static u32 f32_sub(u32 a, u32 b)
{
	return f32_add(a, b ^ G6TS_F32_SIGN);
}

static u32 f32_mul(u32 a, u32 b)
{
	u32 sign = (a ^ b) & G6TS_F32_SIGN;
	u32 ma = a & ~G6TS_F32_SIGN, mb = b & ~G6TS_F32_SIGN;
	u32 siga, sigb;
	int pa, pb;

	if (ma > G6TS_F32_INF || mb > G6TS_F32_INF)
		return G6TS_F32_NAN;
	if (ma == G6TS_F32_INF || mb == G6TS_F32_INF)
		return (ma && mb) ? (sign | G6TS_F32_INF) : G6TS_F32_NAN;
	if (!ma || !mb)
		return sign;
	f32_unpack(ma, &siga, &pa);
	f32_unpack(mb, &sigb, &pb);
	return f32_pack(sign, (unsigned __int128)siga * sigb, pa + pb);
}

static u32 f32_fmadd(u32 a, u32 b, u32 c)
{
	u32 sp = (a ^ b) & G6TS_F32_SIGN;
	u32 ma = a & ~G6TS_F32_SIGN, mb = b & ~G6TS_F32_SIGN, mc = c & ~G6TS_F32_SIGN;
	u32 siga, sigb, sigc;
	int pa, pb, pc;

	if (ma > G6TS_F32_INF || mb > G6TS_F32_INF || mc > G6TS_F32_INF)
		return G6TS_F32_NAN;
	if (ma == G6TS_F32_INF || mb == G6TS_F32_INF || mc == G6TS_F32_INF)
		return f32_add(f32_mul(a, b), c);
	if (!ma || !mb)
		return mc ? c : F32_ZERO;
	if (!mc)
		return f32_mul(a, b);
	f32_unpack(ma, &siga, &pa);
	f32_unpack(mb, &sigb, &pb);
	f32_unpack(mc, &sigc, &pc);
	return f32_add_signed(sp, (unsigned __int128)siga * sigb, pa + pb,
			      c & G6TS_F32_SIGN, sigc, pc);
}

static u32 f32_div(u32 a, u32 b)
{
	u32 sign = (a ^ b) & G6TS_F32_SIGN;
	u32 ma = a & ~G6TS_F32_SIGN, mb = b & ~G6TS_F32_SIGN;
	u32 siga, sigb;
	int pa, pb;
	u64 num, q, rem;

	if (ma > G6TS_F32_INF || mb > G6TS_F32_INF)
		return G6TS_F32_NAN;
	if (!mb)
		return ma ? (sign | G6TS_F32_INF) : G6TS_F32_NAN;
	if (ma == G6TS_F32_INF)
		return mb == G6TS_F32_INF ? G6TS_F32_NAN : (sign | G6TS_F32_INF);
	if (!ma || mb == G6TS_F32_INF)
		return sign;
	f32_unpack(ma, &siga, &pa);
	f32_unpack(mb, &sigb, &pb);
	num = (u64)siga << 32;
	q = div64_u64_rem(num, sigb, &rem);
	return f32_pack(sign, (q << 1) | (rem ? 1 : 0), pa - pb - 33);
}

static u32 f32_sqrt(u32 a)
{
	u32 sig;
	int power, bits;
	unsigned __int128 rad, root = 0, bit;

	if (a > G6TS_F32_INF)
		return G6TS_F32_NAN;
	if (a == G6TS_F32_INF || !(a & ~G6TS_F32_SIGN))
		return a;
	if (a & G6TS_F32_SIGN)
		return G6TS_F32_NAN;
	f32_unpack(a, &sig, &power);
	/* Shift so exponent is even and radicand has ~56 bits for exact rounding. */
	bits = fls(sig);
	rad = (unsigned __int128)sig << (56 - bits);
	power -= (56 - bits);
	if (power & 1) {
		rad <<= 1;
		power--;
	}
	bit = (unsigned __int128)1 << 60;
	while (bit > rad)
		bit >>= 2;
	while (bit) {
		if (rad >= root + bit) {
			rad -= root + bit;
			root = (root >> 1) + bit;
		} else {
			root >>= 1;
		}
		bit >>= 2;
	}
	return f32_pack(0, (root << 1) | (rad ? 1 : 0), (power / 2) - 1);
}

static u64 f64_add(u64 a, u64 b)
{
	u64 ma = a & ~G6TS_F64_SIGN, mb = b & ~G6TS_F64_SIGN;
	u64 siga, sigb;
	int pa, pb;

	if (ma > G6TS_F64_INF || mb > G6TS_F64_INF)
		return G6TS_F64_NAN;
	if (ma == G6TS_F64_INF)
		return (mb == G6TS_F64_INF && a != b) ? G6TS_F64_NAN : a;
	if (mb == G6TS_F64_INF)
		return b;
	f64_unpack(ma, &siga, &pa);
	f64_unpack(mb, &sigb, &pb);
	return f64_add_signed(a & G6TS_F64_SIGN, siga, pa,
			      b & G6TS_F64_SIGN, sigb, pb);
}

static u64 f64_sub(u64 a, u64 b)
{
	return f64_add(a, b ^ G6TS_F64_SIGN);
}

static u64 f64_mul(u64 a, u64 b)
{
	u64 sign = (a ^ b) & G6TS_F64_SIGN;
	u64 ma = a & ~G6TS_F64_SIGN, mb = b & ~G6TS_F64_SIGN;
	u64 siga, sigb;
	int pa, pb;

	if (ma > G6TS_F64_INF || mb > G6TS_F64_INF)
		return G6TS_F64_NAN;
	if (ma == G6TS_F64_INF || mb == G6TS_F64_INF)
		return (ma && mb) ? (sign | G6TS_F64_INF) : G6TS_F64_NAN;
	if (!ma || !mb)
		return sign;
	f64_unpack(ma, &siga, &pa);
	f64_unpack(mb, &sigb, &pb);
	return f64_pack(sign, (unsigned __int128)siga * sigb, pa + pb);
}

static u64 f64_fmadd(u64 a, u64 b, u64 c)
{
	u64 sp = (a ^ b) & G6TS_F64_SIGN;
	u64 ma = a & ~G6TS_F64_SIGN, mb = b & ~G6TS_F64_SIGN, mc = c & ~G6TS_F64_SIGN;
	u64 siga, sigb, sigc;
	int pa, pb, pc;

	if (ma > G6TS_F64_INF || mb > G6TS_F64_INF || mc > G6TS_F64_INF)
		return G6TS_F64_NAN;
	if (ma == G6TS_F64_INF || mb == G6TS_F64_INF || mc == G6TS_F64_INF)
		return f64_add(f64_mul(a, b), c);
	if (!ma || !mb)
		return mc ? c : F64_ZERO;
	if (!mc)
		return f64_mul(a, b);
	f64_unpack(ma, &siga, &pa);
	f64_unpack(mb, &sigb, &pb);
	f64_unpack(mc, &sigc, &pc);
	return f64_add_signed(sp, (unsigned __int128)siga * sigb, pa + pb,
			      c & G6TS_F64_SIGN, sigc, pc);
}

static u64 f64_div(u64 a, u64 b)
{
	u64 sign = (a ^ b) & G6TS_F64_SIGN;
	u64 ma = a & ~G6TS_F64_SIGN, mb = b & ~G6TS_F64_SIGN;
	u64 siga, sigb, q = 0, rem;
	int pa, pb, ba, bb, lead_shift;
	unsigned int i;

	if (ma > G6TS_F64_INF || mb > G6TS_F64_INF)
		return G6TS_F64_NAN;
	if (!mb)
		return ma ? (sign | G6TS_F64_INF) : G6TS_F64_NAN;
	if (ma == G6TS_F64_INF)
		return mb == G6TS_F64_INF ? G6TS_F64_NAN : (sign | G6TS_F64_INF);
	if (!ma || mb == G6TS_F64_INF)
		return sign;
	f64_unpack(ma, &siga, &pa);
	f64_unpack(mb, &sigb, &pb);
	ba = fls64(siga);
	bb = fls64(sigb);
	lead_shift = bb - ba;
	if (lead_shift > 0) {
		siga <<= lead_shift;
		pa -= lead_shift;
	} else if (lead_shift < 0) {
		sigb <<= -lead_shift;
		pb -= -lead_shift;
	}
	rem = siga;
	for (i = 0; i < 60; i++) {
		q <<= 1;
		if (rem >= sigb) {
			rem -= sigb;
			q |= 1;
		}
		rem <<= 1;
	}
	return f64_pack(sign, ((unsigned __int128)q << 1) | (rem ? 1 : 0),
			pa - pb - 60);
}

static u64 f64_sqrt(u64 a)
{
	u64 sig;
	int power, bits;
	unsigned __int128 rad, root = 0, bit;

	if (a > G6TS_F64_INF)
		return G6TS_F64_NAN;
	if (a == G6TS_F64_INF || !(a & ~G6TS_F64_SIGN))
		return a;
	if (a & G6TS_F64_SIGN)
		return G6TS_F64_NAN;
	f64_unpack(a, &sig, &power);
	/* Place radicand around 114 bits so root has ~57 bits (>53) for exact rounding. */
	bits = fls64(sig);
	rad = (unsigned __int128)sig << (114 - bits);
	power -= (114 - bits);
	if (power & 1) {
		rad <<= 1;
		power--;
	}
	bit = (unsigned __int128)1 << 116;
	while (bit > rad)
		bit >>= 2;
	while (bit) {
		if (rad >= root + bit) {
			rad -= root + bit;
			root = (root >> 1) + bit;
		} else {
			root >>= 1;
		}
		bit >>= 2;
	}
	return f64_pack(0, (root << 1) | (rad ? 1 : 0), (power / 2) - 1);
}

/* --- FilterManager (Windows 0x11178) --- */

static void g6ts_pen_kalman_reset(struct g6ts_pen_kalman_state *kf)
{
	memset(kf, 0, sizeof(*kf));
	kf->p00 = F64_0_1;
	kf->p01 = F64_ZERO;
	kf->p11 = F64_0_1;
	kf->q = F64_0_04;
	kf->r = F64_0_4;
}

static void g6ts_pen_angle_filter_reset(struct g6ts_pen_angle_filter *af)
{
	af->count = 0;
	af->hold_count = 0;
	af->last_unwrapped = F64_65535_0;
	af->out_val = G6TS_PEN_TILT_INVALID;
}

void g6ts_pen_filter_reset(struct g6ts_pen_filter_state *st)
{
	memset(st, 0, sizeof(*st));
	g6ts_pen_angle_filter_reset(&st->tilt);
	g6ts_pen_angle_filter_reset(&st->azimuth);
	g6ts_pen_kalman_reset(&st->kalman);
	st->tilt_off_reset = 1;
}

static void g6ts_pen_filter_ema_pos(struct g6ts_pen_filter_state *st,
				    const struct g6ts_pen_filter_tuning *tuning,
				    const s32 border_offset[2],
				    const struct g6ts_pen_filter_node *node,
				    u64 out[2])
{
	u32 prev_state = st->prev_state;
	u32 cur_state = node->sample.kind;
	u32 norm_cur = cur_state == 5 ? 2 : cur_state;
	u32 norm_prev = prev_state == 5 ? 2 : prev_state;
	u32 alpha, alpha_base, vel_denom, dx_s, dy_s, dist2, alpha_cap;
	unsigned int band;

	if (!prev_state) {
		out[0] = f64_from_s32(node->sample.x);
		out[1] = f64_from_s32(node->sample.y);
		return;
	}

	if (norm_prev != norm_cur) {
		st->fit_change_countdown = 0;
		alpha = prev_state == 1 ? F32_1_0 : F32_0_5;
	} else {
		if (prev_state == 1) {
			band = node->hover_band < 4 ? node->hover_band : 0;
			alpha_base = tuning->bands[band].alpha_base;
		} else {
			band = 3;
			alpha_base = st->tool_mode == 2 ?
				tuning->ink_mode2_alpha_base :
				tuning->bands[3].alpha_base;
		}
		vel_denom = tuning->bands[band].vel_denom;
		dx_s = f32_mul(f32_from_s32(st->prev_x - node->sample.x), F32_0_01);
		dy_s = f32_mul(f32_from_s32(st->prev_y - node->sample.y), F32_0_01);
		dist2 = f32_fmadd(dx_s, dx_s, f32_mul(dy_s, dy_s));

		if (prev_state == 1 && node->low_hover) {
			alpha = tuning->low_hover_alpha;
		} else {
			u32 max_alpha = F32_1_0;
			u32 calc;

			if (tuning->fast_move_enable) {
				if (prev_state == 2) {
					bool fast = f32_cmp(dx_s & ~G6TS_F32_SIGN, F32_6_0) > 0 &&
						    f32_cmp(dy_s & ~G6TS_F32_SIGN, F32_6_0) > 0;

					if (!st->fast_active) {
						if (fast) {
							st->fast_cnt++;
							if (st->fast_cnt > 4) {
								st->fast_cnt = 20;
								st->fast_active = 1;
							}
						} else {
							st->fast_cnt = 0;
						}
					} else if (fast) {
						st->fast_cnt = 20;
					} else {
						st->fast_cnt--;
						if (st->fast_cnt < 0) {
							st->fast_cnt = 0;
							st->fast_active = 0;
						}
					}
				}
				if (st->fast_active)
					max_alpha = F32_0_1;
			}
			calc = f32_add(f32_div(f32_mul(f32_sqrt(dist2), F32_100_0), vel_denom),
				       alpha_base);
			alpha = f32_cmp(max_alpha, calc) >= 0 ? calc : max_alpha;
		}

		if (node->noise_mode)
			alpha = tuning->noise_alpha;

		if (st->prev_fit_state[0] != node->fit_state[0] ||
		    st->prev_fit_state[1] != node->fit_state[1] ||
		    node->fit_reset_a || node->fit_reset_b)
			st->fit_change_countdown = tuning->fit_change_frames;

		if (st->fit_change_countdown) {
			st->fit_change_countdown--;
			alpha_cap = tuning->fit_change_alpha_cap;
			if (f32_cmp(alpha_cap, alpha) < 0)
				alpha = alpha_cap;
		}

		if (node->sample.eraser_switch != 1) {
			unsigned int ax;

			for (ax = 0; ax < 2; ax++) {
				if (node->fit_state[ax] >= 4 &&
				    f32_cmp(f32_from_s32(border_offset[ax]), F32_100_0) > 0) {
					alpha_cap = tuning->edge_alpha_cap;
					if (f32_cmp(alpha_cap, alpha) < 0)
						alpha = alpha_cap;
					break;
				}
			}
		}
	}

	st->prev_fit_state[0] = node->fit_state[0];
	st->prev_fit_state[1] = node->fit_state[1];

	out[0] = f32_to_f64(f32_fmadd(f32_from_s32(node->sample.x - st->prev_x),
				      alpha, f32_from_s32(st->prev_x)));
	out[1] = f32_to_f64(f32_fmadd(f32_from_s32(node->sample.y - st->prev_y),
				      alpha, f32_from_s32(st->prev_y)));
}

static void g6ts_pen_filter_kalman_pos(struct g6ts_pen_filter_state *st,
				       const struct g6ts_pen_filter_node *node,
				       u64 out[2])
{
	struct g6ts_pen_kalman_state *kf = &st->kalman;
	u64 raw_x = f64_from_s32(node->sample.x);
	u64 raw_y = f64_from_s32(node->sample.y);

	if (kf->stage == 0) {
		kf->x[0] = raw_x;
		kf->x[1] = raw_y;
		kf->x[2] = F64_ZERO;
		kf->x[3] = F64_ZERO;
		kf->p00 = F64_0_1;
		kf->p01 = F64_ZERO;
		kf->p11 = F64_0_1;
		kf->stage = 1;
	} else {
		u32 conf = node->snr_bits;
		u32 c, diff_c, r_f32;
		u64 dx, dy, dist, vel, v_clamped, q_val;
		u64 p00_n, p01_n, p11_n, s_inv, k0, k1, xp, yp, vx, vy;
		u8 dt;

		kf->stage = 2;
		if (f32_cmp(kf->conf_ema, conf) > 0)
			kf->conf_ema = f32_fmadd(kf->conf_ema, F32_0_2, f32_mul(conf, F32_0_8));
		else
			kf->conf_ema = f32_fmadd(kf->conf_ema, F32_0_8, f32_mul(conf, F32_0_2));

		c = f32_cmp(F32_0_5, kf->conf_ema) > 0 ? F32_0_5 : kf->conf_ema;
		if (f32_cmp(c, F32_1_0) > 0)
			c = F32_1_0;
		diff_c = f32_sub(F32_1_0, c);
		diff_c = f32_add(diff_c, diff_c);
		r_f32 = f32_fmadd(f32_mul(diff_c, diff_c), F32_32_0, F32_0_2);
		kf->r = f32_to_f64(r_f32);

		dt = (u8)(node->frame - kf->prev_seq);
		dx = f64_sub(raw_x, kf->prev_raw_x);
		dy = f64_sub(raw_y, kf->prev_raw_y);
		dist = f64_sqrt(f64_fmadd(dx, dx, f64_mul(dy, dy)));
		vel = dt ? f64_div(dist, f64_from_u32(dt)) : G6TS_F64_INF;
		kf->vel_ema = f64_fmadd(kf->vel_ema, F64_0_8, f64_mul(vel, F64_0_2));

		v_clamped = f64_cmp(F64_ZERO, kf->vel_ema) > 0 ? F64_ZERO : kf->vel_ema;
		if (f64_cmp(v_clamped, F64_200_0) > 0)
			v_clamped = F64_200_0;
		q_val = f64_fmadd(f64_div(v_clamped, F64_200_0), F64_0_2, F64_0_02);
		kf->q = q_val;

		/*
		 * Decoupled 2D constant-decay-velocity Kalman update:
		 * A = [[1, 0.8], [0, 0.8]], C = [1, 0], Q = q*I_2, R = r.
		 */
		xp = f64_fmadd(F64_0_8, kf->x[2], kf->x[0]);
		yp = f64_fmadd(F64_0_8, kf->x[3], kf->x[1]);
		vx = f64_mul(F64_0_8, kf->x[2]);
		vy = f64_mul(F64_0_8, kf->x[3]);

		/* P_pred = A * P * A^T + Q */
		{
			u64 ap00 = f64_fmadd(F64_0_8, kf->p01, kf->p00);
			u64 ap01 = f64_fmadd(F64_0_8, kf->p11, kf->p01);
			u64 ap10 = f64_mul(F64_0_8, kf->p01);
			u64 ap11 = f64_mul(F64_0_8, kf->p11);

			p00_n = f64_add(f64_fmadd(F64_0_8, ap01, ap00), q_val);
			p01_n = f64_mul(F64_0_8, ap01);
			p11_n = f64_add(f64_mul(F64_0_8, ap11), q_val);
			(void)ap10;
		}

		s_inv = f64_div(F64_1_0, f64_add(p00_n, kf->r));
		k0 = f64_mul(p00_n, s_inv);
		k1 = f64_mul(p01_n, s_inv);

		kf->x[0] = f64_fmadd(k0, f64_sub(raw_x, xp), xp);
		kf->x[1] = f64_fmadd(k0, f64_sub(raw_y, yp), yp);
		kf->x[2] = f64_fmadd(k1, f64_sub(raw_x, xp), vx);
		kf->x[3] = f64_fmadd(k1, f64_sub(raw_y, yp), vy);

		/* P = (I - K * C) * P_pred */
		{
			u64 one_minus_k0 = f64_sub(F64_1_0, k0);

			kf->p00 = f64_mul(one_minus_k0, p00_n);
			kf->p01 = f64_mul(one_minus_k0, p01_n);
			kf->p11 = f64_sub(p11_n, f64_mul(k1, p01_n));
		}
	}

	kf->prev_raw_x = raw_x;
	kf->prev_raw_y = raw_y;
	kf->prev_seq = node->frame;
	out[0] = kf->x[0];
	out[1] = kf->x[1];
}

static void g6ts_pen_filter_position(struct g6ts_pen_filter_state *st,
				     const struct g6ts_pen_filter_tuning *tuning,
				     const s32 border_offset[2],
				     struct g6ts_pen_filter_node *node)
{
	u32 prev_mode, cur_state = node->sample.kind;
	u64 pos[2] = { F64_ZERO, F64_ZERO };
	bool force_ema = false;

	if (!st->prev_state) {
		st->active_mode = 0;
		st->blend_rem = 0;
		prev_mode = 0;
	} else {
		prev_mode = st->active_mode;
	}

	if (node->sample.eraser_switch != 1) {
		unsigned int ax;

		for (ax = 0; ax < 2; ax++) {
			if (node->fit_state[ax] >= 4 &&
			    f32_cmp(f32_from_s32(border_offset[ax]), F32_100_0) > 0) {
				force_ema = true;
				break;
			}
		}
	}

	if (force_ema) {
		st->active_mode = 1;
	} else if (prev_mode == 0) {
		st->active_mode = cur_state == 2 ? 2 : 1;
	} else if (prev_mode == 1) {
		if (cur_state == 2)
			st->active_mode = 2;
	} else if (prev_mode == 2) {
		if (cur_state == 1)
			st->active_mode = 1;
	}

	if (st->active_mode != prev_mode) {
		if (st->active_mode == 2)
			g6ts_pen_kalman_reset(&st->kalman);
		if (prev_mode != 0)
			st->blend_rem = st->blend_rem ? (9 - st->blend_rem) : 10;
	}

	if (st->blend_rem) {
		u64 ema_xy[2], kf_xy[2];
		const u64 *old_xy, *new_xy;
		u64 w = f64_from_u32(st->blend_rem);

		g6ts_pen_filter_ema_pos(st, tuning, border_offset, node, ema_xy);
		g6ts_pen_filter_kalman_pos(st, node, kf_xy);
		st->blend_rem--;
		if (st->active_mode == 2) {
			old_xy = ema_xy;
			new_xy = kf_xy;
		} else {
			old_xy = kf_xy;
			new_xy = ema_xy;
		}
		pos[0] = f64_div(f64_fmadd(F64_10_0, new_xy[0],
					   f64_mul(f64_sub(old_xy[0], new_xy[0]), w)),
				 F64_10_0);
		pos[1] = f64_div(f64_fmadd(F64_10_0, new_xy[1],
					   f64_mul(f64_sub(old_xy[1], new_xy[1]), w)),
				 F64_10_0);
	} else if (st->active_mode == 1) {
		g6ts_pen_filter_ema_pos(st, tuning, border_offset, node, pos);
	} else if (st->active_mode == 2) {
		g6ts_pen_filter_kalman_pos(st, node, pos);
	}

	node->sample.x = (s32)f64_to_u32_trunc(f64_add(pos[0], F64_0_5));
	node->sample.y = (s32)f64_to_u32_trunc(f64_add(pos[1], F64_0_5));
	st->prev_fit_state[0] = node->fit_state[0];
	st->prev_fit_state[1] = node->fit_state[1];
}

static void g6ts_pen_filter_jitter_lock(struct g6ts_pen_filter_state *st,
					const struct g6ts_pen_filter_tuning *tuning,
					struct g6ts_pen_filter_node *node)
{
	if (!tuning->jitter_lock_enable || !st->prev_state ||
	    (node->sample.kind == 1) != (st->prev_state == 1)) {
		st->jl_anchor_x = node->sample.x;
		st->jl_anchor_y = node->sample.y;
		st->jl_last_x = node->sample.x;
		st->jl_last_y = node->sample.y;
		st->jl_locked = 0;
		st->jl_count = 0;
		node->jitter_locked = 0;
		return;
	}

	{
		s32 dx = st->jl_anchor_x - node->sample.x;
		s32 dy = st->jl_anchor_y - node->sample.y;
		u32 dist2 = (u32)(dx * dx + dy * dy);
		unsigned int band = node->sample.kind == 1 ?
			(node->hover_band < 4 ? node->hover_band : 0) : 3;

		if (dist2 < tuning->bands[band].jitter_sq) {
			if (st->jl_count > tuning->jitter_lock_frames) {
				st->jl_locked = 1;
				st->jl_anchor_x = st->jl_last_x;
				st->jl_anchor_y = st->jl_last_y;
			} else {
				st->jl_count++;
			}

			if (st->jl_locked) {
				node->sample.x = st->jl_anchor_x;
				node->sample.y = st->jl_anchor_y;
				if (st->fit_change_countdown)
					st->fit_change_countdown--;
				node->jitter_locked = st->jl_locked;
				return;
			}

			st->jl_last_x = node->sample.x;
			st->jl_last_y = node->sample.y;
			node->jitter_locked = 0;
			return;
		}
	}

	st->jl_anchor_x = node->sample.x;
	st->jl_anchor_y = node->sample.y;
	st->jl_last_x = node->sample.x;
	st->jl_last_y = node->sample.y;
	st->jl_locked = 0;
	st->jl_count = 0;
	node->jitter_locked = 0;
}

static void g6ts_pen_filter_angle(struct g6ts_pen_angle_filter *af,
				  u16 *val_io, u32 state, u16 deadband)
{
	u16 in = *val_io;
	s32 unwrapped, out_s32;
	u64 d_in, med;
	unsigned int i, lo, hi;

	if (in == G6TS_PEN_TILT_INVALID) {
		if (af->hold_count && state != 1) {
			af->hold_count--;
			*val_io = af->out_val;
			return;
		}
		af->out_val = G6TS_PEN_TILT_INVALID;
		af->last_unwrapped = F64_65535_0;
		af->count = 0;
		return;
	}

	af->hold_count = 80;
	d_in = f64_from_u32(in);
	if (af->last_unwrapped != F64_65535_0) {
		u64 diff_abs = f64_sub(d_in, af->last_unwrapped) & ~G6TS_F64_SIGN;
		u16 delta = (u16)f64_to_u32_trunc(diff_abs);

		if (delta > G6TS_ANGLE_WRAP_THRESH) {
			if (f64_cmp(d_in, af->last_unwrapped) > 0)
				d_in = f64_sub(d_in, F64_36000_0);
			else
				d_in = f64_add(d_in, F64_36000_0);
		}
	}
	af->last_unwrapped = d_in;
	unwrapped = f64_to_s32_trunc(d_in);

	/* Age existing entries and evict age + 1 >= 79. */
	{
		unsigned int dst = 0;

		for (i = 0; i < af->count; i++) {
			u16 next_age = af->entries[i].age + 1;

			if (next_age < G6TS_PEN_ANGLE_WINDOW_MAX) {
				af->entries[dst].value = af->entries[i].value;
				af->entries[dst].age = next_age;
				dst++;
			}
		}
		af->count = dst;
	}

	/* Binary search upper_bound and insert (unwrapped, age=0). */
	lo = 0;
	hi = af->count;
	while (lo < hi) {
		unsigned int mid = lo + ((hi - lo) >> 1);

		if (unwrapped < af->entries[mid].value)
			hi = mid;
		else
			lo = mid + 1;
	}
	if (af->count < G6TS_PEN_ANGLE_WINDOW_MAX) {
		memmove(&af->entries[lo + 1], &af->entries[lo],
			(af->count - lo) * sizeof(af->entries[0]));
		af->entries[lo].value = unwrapped;
		af->entries[lo].age = 0;
		af->count++;
	}

	if (!af->count) {
		af->out_val = G6TS_PEN_TILT_INVALID;
		*val_io = G6TS_PEN_TILT_INVALID;
		return;
	}

	if (af->count & 1) {
		med = f64_from_s32(af->entries[af->count >> 1].value);
	} else {
		u64 a = f64_from_s32(af->entries[(af->count >> 1) - 1].value);
		u64 b = f64_from_s32(af->entries[af->count >> 1].value);

		med = f64_mul(f64_add(a, b), F64_0_5);
	}

	if (af->out_val == G6TS_PEN_TILT_INVALID) {
		out_s32 = f64_to_s32_trunc(med);
	} else {
		u64 prev_d = f64_from_u32(af->out_val);
		u64 diff_abs = f64_sub(med, prev_d) & ~G6TS_F64_SIGN;
		u16 delta = (u16)f64_to_u32_trunc(diff_abs);

		if (delta > G6TS_ANGLE_WRAP_THRESH) {
			if (f64_cmp(med, prev_d) > 0)
				med = f64_sub(med, F64_36000_0);
			else
				med = f64_add(med, F64_36000_0);
			diff_abs = f64_sub(med, prev_d) & ~G6TS_F64_SIGN;
			delta = (u16)f64_to_u32_trunc(diff_abs);
		}
		if (delta >= deadband) {
			u32 med_f = f64_to_f32(med);
			u32 prev_f = f32_from_u32(af->out_val);
			u32 blended = f32_fmadd(prev_f, F32_0_9, f32_mul(med_f, F32_0_1));

			out_s32 = f32_to_s32_trunc(blended);
		} else {
			out_s32 = af->out_val;
		}
	}

	{
		s32 q = out_s32 / G6TS_ANGLE_FULL_TURN;
		s32 wrapped = (1 - q) * G6TS_ANGLE_FULL_TURN + out_s32;
		u16 final_val = (u16)(wrapped % G6TS_ANGLE_FULL_TURN);

		af->out_val = final_val;
		*val_io = final_val;
	}
}

void g6ts_pen_filter_process(struct g6ts_pen_filter_state *st,
			     const struct g6ts_pen_filter_tuning *tuning,
			     const s32 border_offset[2],
			     u32 tool_mode,
			     struct g6ts_pen_filter_node *nodes,
			     unsigned int count)
{
	unsigned int i;

	st->tool_mode = tool_mode;

	for (i = 0; i < count; i++) {
		struct g6ts_pen_filter_node *node = &nodes[i];
		s32 raw_x, raw_y;

		if (node->sample.kind > 1)
			st->ink_frame_count++;
		else
			st->ink_frame_count = 0;

		if (node->sample.kind) {
			raw_x = node->sample.x;
			raw_y = node->sample.y;

			g6ts_pen_filter_position(st, tuning, border_offset, node);
			st->prev_x = node->sample.x;
			st->prev_y = node->sample.y;

			/* Tilt-offset EMA (0x11214..0x112fc). */
			if (!node->tilt_off_valid) {
				st->tilt_off_valid = 0;
			} else {
				bool reinit = !st->tilt_off_valid;

				if (!reinit) {
					if ((node->sample.kind == 2 || node->sample.kind == 3) ||
					    node->tilt_off_force_reset) {
						if (st->tilt_off_reset)
							reinit = true;
						st->tilt_off_reset = 0;
					} else if (node->sample.kind == 1 && !node->pos_state) {
						st->tilt_off_reset = 1;
					}
				}
				if (reinit) {
					st->tilt_off_x = f32_from_s32(node->tilt_off_x);
					st->tilt_off_y = f32_from_s32(node->tilt_off_y);
					st->tilt_off_valid = 1;
				} else if (!node->tilt_off_hold) {
					u32 a = tuning->tilt_offset_alpha;
					u32 oma = f32_sub(F32_1_0, a);

					st->tilt_off_x = f32_fmadd(oma, st->tilt_off_x,
								   f32_mul(f32_from_s32(node->tilt_off_x), a));
					st->tilt_off_y = f32_fmadd(oma, st->tilt_off_y,
								   f32_mul(f32_from_s32(node->tilt_off_y), a));
				}
				node->sample.x += f32_to_s32_trunc(st->tilt_off_x);
				node->sample.y += f32_to_s32_trunc(st->tilt_off_y);
			}

			g6ts_pen_filter_jitter_lock(st, tuning, node);

			st->prev_seq = node->frame;
			node->raw_x = raw_x;
			node->raw_y = raw_y;

			g6ts_pen_filter_angle(&st->tilt, &node->sample.polar.tilt,
					      node->sample.kind, tuning->tilt_deadband);
			g6ts_pen_filter_angle(&st->azimuth, &node->sample.polar.azimuth,
					      node->sample.kind, tuning->azimuth_deadband);
			if (node->sample.polar.tilt == G6TS_PEN_TILT_INVALID)
				node->sample.polar.azimuth = G6TS_PEN_TILT_INVALID;

			/* Pressure EMA + deadband (0x113d0..0x11464). */
			if (node->sample.kind == 1) {
				st->prev_pressure = 0;
				node->sample.pressure = 0;
			} else {
				u16 prev_p = st->prev_pressure;
				u16 cur_p = node->sample.pressure;

				if (!prev_p) {
					st->prev_pressure = cur_p;
				} else {
					u16 diff = cur_p > prev_p ? cur_p - prev_p : prev_p - cur_p;

					if (diff >= tuning->pressure_deadband) {
						u32 pa = tuning->pressure_alpha;
						u32 oma = f32_sub(F32_1_0, pa);
						u32 blended = f32_fmadd(f32_from_u32(cur_p), pa,
									f32_mul(oma, f32_from_u32(prev_p)));

						st->prev_pressure = (u16)f32_to_u32_trunc(blended);
					} else if (cur_p == 4096) {
						st->prev_pressure = 4096;
					}
				}
				node->sample.pressure = st->prev_pressure;
			}
		}

		st->prev_state = node->sample.kind;
	}
}

/* --- PenPredictor (Windows 0x0C930) --- */

void g6ts_pen_predictor_reset(struct g6ts_pen_predictor_state *st)
{
	st->settled = 0;
	st->looking = 0;
	st->oob_hold = 0;
	st->buf_count = 0;
	st->has_prev = 0;
	st->has_prev2 = 0;
}

static u8 g6ts_pen_edge_mask(s32 x, s32 y, s16 margin, const s32 bounds[4])
{
	u8 mask = 0;

	if (x < bounds[0] + (s32)margin)
		mask = 1;
	else if (bounds[1] - x < (s32)margin)
		mask = 4;

	if (y < bounds[2] + (s32)margin)
		mask |= 2;
	else if (bounds[3] - y < (s32)margin)
		mask |= 8;

	return mask;
}

static void g6ts_pen_intersect_edge(s32 *out_x, s32 *out_y,
				    s32 x0, s32 y0, s32 x1, s32 y1,
				    u8 edge, const s32 bounds[4])
{
	s32 y = -1;

	*out_y = -1;
	if (edge & 0x5) {
		s32 bx = (edge & 1) ? bounds[0] : bounds[1];

		*out_x = bx;
		if (x1 == x0) {
			y = y1;
			*out_y = y;
		} else {
			y = ((bx - x0) * (y1 - y0)) / (x1 - x0) + y0;
			*out_y = y;
			if (y < bounds[2])
				edge |= 2;
		}
		if (y > bounds[3]) {
			*out_y = -1;
			edge |= 8;
			y = -1;
		}
	}
	if (y < bounds[2]) {
		s32 by = (edge & 2) ? bounds[2] : bounds[3];

		*out_y = by;
		if (y1 == y0) {
			*out_x = x1;
		} else {
			s32 num = (by - y1) * x0 - (by - y0) * x1;

			*out_x = num / (y0 - y1);
		}
	}
}

static bool g6ts_pen_entry_axis_fast(const struct g6ts_pen_filter_node *n0,
				     const struct g6ts_pen_filter_node *n1,
				     u16 thresh, u8 edge)
{
	u8 dt = (u8)(n1->frame - n0->frame);
	s32 delta = 0;

	if (!dt)
		return false;
	switch (edge) {
	case 1:
		delta = n1->raw_x - n0->raw_x;
		break;
	case 4:
		delta = n0->raw_x - n1->raw_x;
		break;
	case 2:
		delta = n1->raw_y - n0->raw_y;
		break;
	case 8:
		delta = n0->raw_y - n1->raw_y;
		break;
	default:
		delta = 0;
		break;
	}
	return (delta / (s32)dt) >= (s32)thresh;
}

static u8 g6ts_pen_entry_fast_edges(const struct g6ts_pen_filter_node *n0,
				    const struct g6ts_pen_filter_node *n1,
				    u16 thresh, u8 mask)
{
	u8 res = 0;

	if ((mask & 0x5) && g6ts_pen_entry_axis_fast(n0, n1, thresh, mask & 0x5))
		res |= mask & 0x5;
	if ((mask & 0xa) && g6ts_pen_entry_axis_fast(n0, n1, thresh, mask & 0xa))
		res |= mask & 0xa;
	return res;
}

static unsigned int g6ts_pen_predictor_entry(struct g6ts_pen_predictor_state *st,
					     const struct g6ts_pen_predictor_tuning *tuning,
					     const s32 bounds[4],
					     u8 pen_type,
					     const struct g6ts_pen_filter_node *node,
					     struct g6ts_pen_filter_node *out,
					     unsigned int out_cap)
{
	unsigned int n = 0;
	u8 edge;

	if (!node->sample.kind) {
		st->settled = 0;
		if (!st->buf_count) {
			if (out_cap)
				out[n++] = *node;
			return n;
		}
		if (n < out_cap)
			out[n++] = st->buf[0];
		if (st->buf_count > 1 && n < out_cap)
			out[n++] = st->buf[1];
		if (n < out_cap)
			out[n++] = *node;
		st->buf_count = 0;
		return n;
	}

	if (!st->looking) {
		unsigned int idx = pen_type < 5 ? pen_type : 0;

		st->lookahead_dist = tuning->entry_dist[idx];
		edge = g6ts_pen_edge_mask(node->sample.x, node->sample.y, 0, bounds);
		if (edge) {
			if (node->sample.kind == 2 || node->sample.kind == 5) {
				st->entry_edge = edge;
				st->buf[0] = *node;
				st->buf_count = 1;
				st->oob_hold = 1;
				return 0;
			}
			st->buf_count = 0;
			st->oob_hold = 0;
			return 0;
		}

		if (st->oob_hold) {
			st->buf_count = 0;
			st->oob_hold = 0;
			if (node->sample.kind == 2 || node->sample.kind == 5) {
				g6ts_pen_intersect_edge(&st->buf[0].sample.x,
							&st->buf[0].sample.y,
							st->buf[0].sample.x,
							st->buf[0].sample.y,
							node->sample.x,
							node->sample.y,
							(u8)st->entry_edge,
							bounds);
				st->settled = 1;
				if (n < out_cap)
					out[n++] = st->buf[0];
				if (n < out_cap)
					out[n++] = *node;
				return n;
			}
		}

		if (!node->sample.contact_state) {
			u32 scaled = f32_mul(f32_from_s32(st->lookahead_dist), F32_0_6);

			st->lookahead_dist = (s16)f32_to_s32_trunc(scaled);
		}

		{
			u32 scale_f = f32_mul(f32_from_u32((u32)tuning->entry_scale * 100U),
					      F32_0_001);
			s16 margin = (s16)f32_to_s32_trunc(f32_mul(scale_f,
								   f32_from_s32(st->lookahead_dist)));

			st->entry_scale_f32 = scale_f;
			edge = g6ts_pen_edge_mask(node->raw_x, node->raw_y, margin, bounds);
			st->entry_edge = edge;
			if (edge) {
				st->buf[0] = *node;
				st->looking = 1;
				st->buf_count = 1;
				return 0;
			}
			st->settled = 1;
			if (n < out_cap)
				out[n++] = *node;
			return n;
		}
	}

	/* st->looking != 0 */
	if (st->buf_count == 1) {
		if (!node->sample.contact_state) {
			u32 scaled = f32_mul(f32_from_s32(st->lookahead_dist), F32_0_6);

			st->lookahead_dist = (s16)f32_to_s32_trunc(scaled);
		}
		st->buf[1] = *node;
		st->buf_count = 2;
		return 0;
	}

	/* st->buf_count == 2: third sample decides whether to extrapolate buf[0] to edge. */
	if (node->sample.contact_state) {
		u16 spd_thresh = st->buf[0].sample.contact_state ? 10 : 45;
		u8 fast = g6ts_pen_entry_fast_edges(&st->buf[0], node, spd_thresh,
						    (u8)st->entry_edge);

		if (fast) {
			s32 ix = 0, iy = 0;
			u8 dt = (u8)(node->frame - st->buf[0].frame);

			g6ts_pen_intersect_edge(&ix, &iy,
						st->buf[1].sample.x, st->buf[1].sample.y,
						node->sample.x, node->sample.y,
						fast, bounds);
			if (dt) {
				u32 dx0 = f32_from_s32(st->buf[0].raw_x - ix);
				u32 dy0 = f32_from_s32(st->buf[0].raw_y - iy);
				u32 dx1 = f32_from_s32(node->raw_x - st->buf[0].raw_x);
				u32 dy1 = f32_from_s32(node->raw_y - st->buf[0].raw_y);
				u32 dist_in = f32_sqrt(f32_fmadd(dx1, dx1, f32_mul(dy1, dy1)));
				u32 dist_edge = f32_sqrt(f32_fmadd(dx0, dx0, f32_mul(dy0, dy0)));
				u32 spd = f32_div(dist_in, f32_mul(f32_from_u32(dt), F32_3_75));
				u32 max_spd = st->entry_scale_f32;
				u32 limit;

				if (f32_cmp(spd, max_spd) >= 0)
					spd = max_spd;
				limit = f32_mul(spd, f32_from_s32(st->lookahead_dist));
				if (f32_cmp(dist_edge, limit) < 0) {
					st->buf[0].sample.x = ix;
					st->buf[0].sample.y = iy;
					if (!st->buf[1].sample.contact_state) {
						st->buf[1].sample.polar = node->sample.polar;
						st->buf[1].sample.pressure = node->sample.pressure;
						st->buf[1].sample.contact_state = node->sample.contact_state;
					}
					if (!st->buf[0].sample.contact_state) {
						st->buf[0].sample.polar = st->buf[1].sample.polar;
						st->buf[0].sample.pressure = st->buf[1].sample.pressure;
						st->buf[0].sample.contact_state = st->buf[1].sample.contact_state;
					}
				}
			}
		}
	}

	st->settled = 1;
	if (n < out_cap)
		out[n++] = st->buf[0];
	if (st->buf_count > 1 && n < out_cap)
		out[n++] = st->buf[1];
	if (n < out_cap)
		out[n++] = *node;
	st->buf_count = 0;
	return n;
}

static u8 g6ts_pen_predictor_clip(struct g6ts_pen_predictor_state *st,
				  const struct g6ts_pen_predictor_tuning *tuning,
				  const s32 bounds[4],
				  struct g6ts_pen_filter_node *node)
{
	u8 inner, outer;

	if ((!st->settled && tuning->enabled) || !node->sample.kind) {
		node->sample.kind = 0;
		st->settled = 0;
		st->looking = 0;
		return 0;
	}

	inner = g6ts_pen_edge_mask(node->sample.x, node->sample.y,
				   (s16)tuning->clip_inner_margin, bounds);
	if (!inner)
		return 0;

	outer = g6ts_pen_edge_mask(node->sample.x, node->sample.y,
				   (s16)(-tuning->clip_outside_margin), bounds);
	if (!outer && st->has_prev) {
		g6ts_pen_intersect_edge(&node->sample.x, &node->sample.y,
					st->prev.sample.x, st->prev.sample.y,
					node->sample.x, node->sample.y,
					inner, bounds);
		return 0;
	}

	node->sample.kind = 0;
	st->settled = 0;
	st->looking = 0;
	return outer;
}

static u8 g6ts_pen_exit_axis_fast(s32 p2x, s32 p2y, s32 p1x, s32 p1y,
				  u8 dt, u16 thresh, u8 edge)
{
	s32 delta = 0;

	if (!dt)
		return 0;
	switch (edge) {
	case 1:
		delta = p2x - p1x;
		break;
	case 4:
		delta = p1x - p2x;
		break;
	case 2:
		delta = p2y - p1y;
		break;
	case 8:
		delta = p1y - p2y;
		break;
	default:
		delta = 0;
		break;
	}
	return (delta / (s32)dt) >= (s32)thresh ? edge : 0;
}

unsigned int g6ts_pen_predictor_process(struct g6ts_pen_predictor_state *st,
					const struct g6ts_pen_predictor_tuning *tuning,
					const s32 bounds[4],
					u8 pen_type,
					const struct g6ts_pen_filter_node *in,
					unsigned int in_count,
					struct g6ts_pen_filter_node *out,
					unsigned int out_cap)
{
	struct g6ts_pen_filter_node *stage1 = st->stage1;
	unsigned int s1_count = 0, out_n = 0, i;

	if (!in_count)
		return 0;

	if (!st->settled && tuning->enabled) {
		for (i = 0; i < in_count; i++) {
			if (!st->settled) {
				s1_count += g6ts_pen_predictor_entry(
					st, tuning, bounds, pen_type, &in[i],
					&stage1[s1_count],
					G6TS_PEN_PREDICT_QUEUE_MAX - s1_count);
			} else if (s1_count < G6TS_PEN_PREDICT_QUEUE_MAX) {
				stage1[s1_count++] = in[i];
			}
		}
	} else {
		for (i = 0; i < in_count && s1_count < G6TS_PEN_PREDICT_QUEUE_MAX; i++)
			stage1[s1_count++] = in[i];
	}

	for (i = 0; i < s1_count; i++) {
		struct g6ts_pen_filter_node cur = stage1[i];
		u8 clip_edge = g6ts_pen_predictor_clip(st, tuning, bounds, &cur);

		if (tuning->enabled && !cur.sample.kind && st->has_prev2) {
			u8 exit_edge = clip_edge;

			if (!exit_edge)
				exit_edge = g6ts_pen_edge_mask(st->prev.raw_x, st->prev.raw_y,
							       0, bounds);
			if (!exit_edge) {
				u8 dt_cur = (u8)(cur.frame - st->prev.frame);
				u8 dt_prev = (u8)(st->prev.frame - st->prev2_seq);
				s32 px = st->prev.raw_x;
				s32 py = st->prev.raw_y;

				if (dt_prev) {
					u32 dtf_c = f32_from_u32(dt_cur);
					u32 dtf_p = f32_from_u32(dt_prev);

					px += f32_to_s32_trunc(f32_mul(f32_div(f32_from_s32(st->prev.raw_x - st->prev2_raw_x), dtf_p), dtf_c));
					py += f32_to_s32_trunc(f32_mul(f32_div(f32_from_s32(st->prev.raw_y - st->prev2_raw_y), dtf_p), dtf_c));
				}
				exit_edge = g6ts_pen_edge_mask(px, py, 0, bounds);
				if (!exit_edge) {
					unsigned int ef = cur.edge_flag ? 1 : 0;
					u8 near_edge = g6ts_pen_edge_mask(px, py,
									  (s16)tuning->exit_margin[ef],
									  bounds);

					if (near_edge) {
						u16 spd = tuning->exit_speed[ef];

						if (near_edge & 0x5)
							exit_edge |= g6ts_pen_exit_axis_fast(
								st->prev2_raw_x, st->prev2_raw_y,
								st->prev.raw_x, st->prev.raw_y,
								dt_prev, spd, near_edge & 0x5);
						if (near_edge & 0xa)
							exit_edge |= g6ts_pen_exit_axis_fast(
								st->prev2_raw_x, st->prev2_raw_y,
								st->prev.raw_x, st->prev.raw_y,
								dt_prev, spd, near_edge & 0xa);
					}
				}
			}

			if (exit_edge) {
				struct g6ts_pen_filter_node extra = st->prev;

				g6ts_pen_intersect_edge(&extra.sample.x, &extra.sample.y,
							st->prev2_x, st->prev2_y,
							st->prev.sample.x, st->prev.sample.y,
							exit_edge, bounds);
				if (out_n < out_cap)
					out[out_n++] = extra;
				cur.sample.contact_state = 1;
				st->has_prev = 0;
				st->has_prev2 = 0;
			}
		}

		if (cur.sample.kind) {
			if (st->has_prev && cur.sample.kind != 4 && cur.sample.kind != 1) {
				st->prev2_x = st->prev.sample.x;
				st->prev2_y = st->prev.sample.y;
				st->prev2_raw_x = st->prev.raw_x;
				st->prev2_raw_y = st->prev.raw_y;
				st->prev2_seq = st->prev.frame;
				st->has_prev2 = 1;
			} else {
				st->has_prev2 = 0;
			}
			st->prev = cur;
			st->has_prev = 1;
		} else {
			st->has_prev2 = 0;
			st->has_prev = 0;
		}

		if (out_n < out_cap)
			out[out_n++] = cur;
	}

	return out_n;
}

u32 g6ts_pen_interp_snr(u8 t0, u32 p0, u8 t1, u32 p1, u8 t2, u32 p2,
			u8 ti, u8 anchor_count)
{
	u32 val = p2;

	if (anchor_count >= 2 && f32_cmp(p1, p2) != 0) {
		s32 dt1 = (u8)(t1 - t0);
		s32 dt2 = (u8)(t2 - t0);
		s32 dti = (u8)(ti - t0);
		s32 diff = dt1 - dt2;
		s32 u_i = dti - dt2;
		s32 m12 = dt1 * dt2;
		s32 prod = dt2 * diff * dt1;

		if (prod && diff) {
			u32 f_dt1 = f32_from_s32(dt1);
			u32 f_dt2 = f32_from_s32(dt2);
			u32 f_u = f32_from_s32(u_i);
			u32 f_m12 = f32_from_s32(m12);
			u32 s16 = f32_sub(p2, p0);
			u32 s17 = f32_sub(p0, p1);
			u32 s18 = f32_add(p0, p0);
			u32 s22 = f32_from_s32(prod << 1);
			u32 s25 = f32_mul(s16, f_dt1);
			u32 s24 = f32_mul(s17, f_dt2);
			u32 s19 = f32_add(s18, p1);
			u32 s20 = f32_mul(f32_fmadd(p2 ^ G6TS_F32_SIGN, F32_3_0, s19), f_m12);
			u32 s21 = f32_fmadd(f_dt1, s25, s20);
			u32 s23 = f32_fmadd(f_dt2 ^ G6TS_F32_SIGN, s24, s21);
			u32 s26 = f32_div(s23, s22);
			u32 den2 = f32_from_s32(-(diff * prod * 2));
			u32 c3 = f32_div(f32_add(s24, s25), den2);
			u32 t = f32_fmadd(f32_mul(c3, f_u), f_u, s26);

			val = f32_fmadd(t, f_u, p2);
		}
	} else if (anchor_count == 1 && f32_cmp(p1, p2) != 0) {
		u8 dt2 = (u8)(t2 - t1);
		u8 dti = (u8)(ti - t1);

		if (dt2)
			val = f32_fmadd(f32_sub(p2, p1),
					f32_div(f32_from_u32(dti), f32_from_u32(dt2)), p1);
	}

	if (f32_cmp(val, F32_1_0) > 0)
		val = F32_1_0;
	if (f32_cmp(val, F32_ZERO) < 0)
		val = F32_ZERO;
	return val;
}
