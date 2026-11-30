import { describe, expect, it } from 'vitest'

import {
  familyMembers,
  findOfferById,
  memberLabel,
  merchantInDetail,
  merchantLabel,
  merchantOfferForSku,
  merchantOffers,
  offerMerchantId,
  preferredOfferId,
  resolveActiveOffer,
  resolveContextOffer,
  siblingTarget,
} from '../utils/variantFamily'

const OFFER_A = {
  public_id: 'offer-a',
  price: '1499.0000',
  merchant: { public_id: 'merchant-a', display_name: 'Seller A', slug: 'seller-a' },
}
const OFFER_B = {
  public_id: 'offer-b',
  price: '1999.0000',
  merchant: { public_id: 'merchant-b', display_name: 'Seller B', slug: 'seller-b' },
}

const FAMILY = {
  variant_family: {
    family_key: 'title:d44d8a2619cb',
    axis_hint: 'Model/Style',
    representative_spu_public_id: 'spu-max',
    members: [
      {
        spu_public_id: 'spu-max',
        title: 'Hypershell X Max S',
        axis_label: 'Max S',
        is_current: true,
        skus: [{ sku_public_id: 'sku-max', offers: [OFFER_A] }],
      },
      {
        spu_public_id: 'spu-ultra',
        title: 'Hypershell X Ultra S',
        axis_label: 'Ultra S',
        is_current: false,
        skus: [{ sku_public_id: 'sku-ultra', offers: [OFFER_B] }],
      },
    ],
  },
}

describe('variantFamily helpers', () => {
  it('returns family members only for multi-SPU families', () => {
    expect(familyMembers(FAMILY)).toHaveLength(2)
    expect(familyMembers({ variant_family: null })).toEqual([])
    expect(
      familyMembers({ variant_family: { members: [FAMILY.variant_family.members[0]] } }),
    ).toEqual([])
  })

  it('falls back to the single offer when no offers list exists', () => {
    expect(merchantOffers({ offer: OFFER_A })).toEqual([OFFER_A])
    expect(merchantOffers(null)).toEqual([])
  })

  it('resolves the active offer by id, then default offer, then first', () => {
    const sku = { offer: OFFER_A, offers: [OFFER_A, OFFER_B] }
    expect(resolveActiveOffer(sku, 'offer-b')).toEqual(OFFER_B)
    expect(resolveActiveOffer(sku, 'missing')).toEqual(OFFER_A)
    expect(resolveActiveOffer({ offers: [OFFER_B] }, '')).toEqual(OFFER_B)
    expect(resolveActiveOffer({ offers: [] }, 'x')).toBeNull()
  })

  it('keeps the same seller across spec switches when possible', () => {
    const target = { offer: OFFER_A, offers: [OFFER_A, OFFER_B] }
    expect(preferredOfferId(target, OFFER_B)).toBe('offer-b')
    expect(preferredOfferId(target, { merchant: { public_id: 'nope' }, public_id: 'x' })).toBe('')
  })

  it('builds a sibling link carrying the same seller offer and from=merchant', () => {
    const target = siblingTarget(FAMILY.variant_family.members[1], OFFER_A, { from: 'merchant' })
    expect(target.path).toBe('/p/spu-ultra')
    // 对方只有 offer-b（不同商家）→ 不带 offer，但必须带 ?merchant= 保住商家上下文
    expect(target.query).toEqual({ from: 'merchant', merchant: 'merchant-a' })

    const sameSeller = siblingTarget(
      {
        spu_public_id: 'spu-ultra',
        skus: [{ offers: [{ ...OFFER_B, merchant: OFFER_A.merchant }] }],
      },
      OFFER_A,
    )
    expect(sameSeller.query.offer).toBe('offer-b')
    expect(sameSeller.query.merchant).toBe('merchant-a')
  })

  it('accepts an explicit seller id for sibling links when the current offer is gone', () => {
    const target = siblingTarget(FAMILY.variant_family.members[1], null, { from: 'merchant' }, 'merchant-a')
    expect(target.query).toEqual({ from: 'merchant', merchant: 'merchant-a' })
    // 无商家上下文时不写 merchant（直达 PDP 行为不变）
    expect(siblingTarget(FAMILY.variant_family.members[1], null, {}).query).toEqual({})
  })

  it('reads the seller id from every payload shape', () => {
    expect(offerMerchantId(OFFER_A)).toBe('merchant-a')
    expect(offerMerchantId({ merchant_public_id: 'merchant-x' })).toBe('merchant-x')
    expect(offerMerchantId({ merchant: { id: 'merchant-y' } })).toBe('merchant-y')
    expect(offerMerchantId(null)).toBe('')
  })

  it('finds an offer by public id across skus', () => {
    const skus = [{ offer: OFFER_A, offers: [OFFER_A] }, { offers: [OFFER_B] }]
    expect(findOfferById(skus, 'offer-b')).toEqual(OFFER_B)
    expect(findOfferById(skus, 'missing')).toBeNull()
    expect(findOfferById(skus, '')).toBeNull()
  })

  it('never falls back to another seller when a seller context is set', () => {
    // 该 SKU 只有 offer-a；商家 B 上下文 → 无 offer 且标记 unavailable
    const onlyA = { offer: OFFER_A, offers: [OFFER_A] }
    expect(merchantOfferForSku(onlyA, 'merchant-b')).toBeNull()
    expect(resolveContextOffer(onlyA, 'offer-a', 'merchant-b')).toEqual({
      offer: null,
      merchantUnavailable: true,
    })
    // 商家 A 上下文 → 就算 URL 的 offer 是 B，也只给 A（不跨商家）
    expect(resolveContextOffer(onlyA, 'offer-b', 'merchant-a').offer).toEqual(OFFER_A)
    // 无商家上下文 → 历史行为（默认 offer）
    expect(resolveContextOffer(onlyA, '', '')).toEqual({
      offer: OFFER_A,
      merchantUnavailable: false,
    })
  })

  it('prefers the context seller when switching skus', () => {
    const target = { offer: OFFER_A, offers: [OFFER_A, OFFER_B] }
    // 当前 offer 为空（该商家不卖上一格）也要按上下文商家选
    expect(preferredOfferId(target, null, 'merchant-b')).toBe('offer-b')
  })

  it('looks up seller display info across the variant family', () => {
    expect(merchantInDetail(FAMILY, 'merchant-b')).toEqual(OFFER_B.merchant)
    expect(merchantInDetail({ skus: [{ offers: [OFFER_A] }] }, 'merchant-a')).toEqual(
      OFFER_A.merchant,
    )
    expect(merchantInDetail(FAMILY, 'merchant-none')).toBeNull()
  })

  it('labels members and sellers with readable fallbacks', () => {
    expect(memberLabel({ axis_label: 'Ultra S' })).toBe('Ultra S')
    expect(memberLabel({ title: 'Some product' })).toBe('Some product')
    expect(memberLabel({}, 2)).toBe('Option 3')
    expect(merchantLabel(OFFER_A)).toBe('Seller A')
    expect(merchantLabel(null)).toBe('')
  })
})
