<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useCartActions } from '../composables/useCart'
import { useLocale } from '../composables/useLocale'
import { useUiToast } from '../composables/useUiToast'
import { useWishlist } from '../composables/useWishlist'

const { t } = useLocale()

import { formatDisplayPrice, isDeliveryLabel, isPromoLabel } from '../utils/display'
import { soldDisplayLabel } from '../utils/saleLabel'

// Shared product card aligned to the joybuy.co.uk card spec (sampled from
// the Bestsellers floor, 2026-11-04): white 12px-radius card, full-width
// square image, 6px text inset, brand in bold, a two-line 16px/500 title
// clamped with an ellipsis, red price on the left with a 40px round add
// button on the right. Bestseller mode (`rank` > 0) shows the positional
// badge and hides the rating stars like the real floor; marketing labels
// 2026-12-01（用户拍板）：全站去掉【商家】【Joybuy自营】归属标签——自营徽标行
// 整体移除，卡片底部只保留【+】加购按钮（ADR-0003 的徽标口径废止）。
// 2026-11-03「营销标签一律不渲染」的旧口径仅对 discount/promo/delivery
// 标签继续生效。An optional `viewed_count` on the product renders the real
// floor's "viewed in 72 hours" line when data exists.
const props = defineProps({
  product: {
    type: Object,
    required: true,
  },
  rank: {
    type: Number,
    default: 0,
  },
  // 频道页楼层卡不显示星级评分行（真站楼层卡没有评分，只有首页/搜索卡有）。
  // 默认 true，首页/搜索/精选好物的渲染结果不变。
  showRating: {
    type: Boolean,
    default: true,
  },
  // 频道页楼层卡价格/徽标口径（2026-11-23 用户拍板）：价格一律后台零售价
  // retail_price（2026-11-30 起全站默认口径，见下方 `price`），该 prop 额外
  // 关闭促销徽标与划线原价；不乘折扣。
  useRetailPrice: {
    type: Boolean,
    default: false,
  },
  // 频道页卡片不显示品牌行（真站楼层卡没有品牌，2026-11-24）。默认 true，
  // 首页/搜索/购物车卡片渲染结果不变；频道页楼层仍由页面 :deep() 隐藏，
  // 精选好物走该 prop。
  showBrand: {
    type: Boolean,
    default: true,
  },
  // 自营徽标（ADR-0003 恢复）：默认显示「Joybuy自营」+ 品牌 icon；
  // 商家店铺页等归属场景可传 false 关闭。
  showSelfOperated: {
    type: Boolean,
    default: true,
  },
})

// 全站价格口径（2026-12-04 规格价更新）：商品卡展示**最低规格价**
// ``price_min``（后端 = 该 SPU 全部在售 SKU 的最低成交价，回写后即「最低规格价」，
// 与 PDP 默认规格价同源），价格缺失时依次回退 ``family_max_price`` →
// ``retail_price`` → ``price``。频道页楼层（``useRetailPrice``）保持用户既定
// 口径「一律后台零售价」，不走最低规格价。
const retailPriceText = computed(() => {
  const raw = props.product.retail_price
  return raw === null || raw === undefined || String(raw).trim() === ''
    ? ''
    : String(raw).trim()
})

const price = computed(() => {
  if (props.useRetailPrice && retailPriceText.value) {
    // retail_price 契约是十进制字符串；万一带币种符号则原样展示。
    return formatDisplayPrice(retailPriceText.value) ?? retailPriceText.value
  }
  // 批次 DB（2026-11-27）：同款族卡片原本显示族内最高价；2026-12-04 起
  // 最低规格价优先（卡片价 = PDP 默认规格价），族内价仅作为缺价兜底。
  const display =
    props.product.price_min ??
    props.product.family_max_price ??
    retailPriceText.value ??
    props.product.price
  if (display === null || display === undefined || display === '') return null
  return formatDisplayPrice(display) ?? String(display)
})

// 划线原价：只在数据里真的带有更高的原价时渲染（真站折扣卡 14/500/20
// line-through）。搜索/推荐接口目前不返回原价字段，因此首页与搜索页的卡片
// 渲染结果不变；频道页的配色/字号由该页 :deep() 覆盖。
// 零售价口径下一律不出划线价（用户明确：不显示折扣）。
const originalPrice = computed(() => {
  if (retailPriceText.value) return null
  if (props.useRetailPrice) return null
  const raw = props.product.original_price ?? props.product.compare_at_price ?? null
  if (raw === null || raw === undefined || raw === '') return null
  const original = Number(raw)
  const current = Number(props.product.price_min ?? props.product.price)
  if (!Number.isFinite(original) || !Number.isFinite(current) || original <= current) return null
  return formatDisplayPrice(original)
})

const image = computed(() => {
  const path = props.product.image_path || props.product.image
  return typeof path === 'string' && path ? path : ''
})

const href = computed(
  () => props.product.href || `/p/${props.product.spu_public_id || props.product.public_id || ''}`,
)

const brand = computed(() => {
  const name = props.product.brand_name || props.product.brand
  return typeof name === 'string' ? name : ''
})

const viewed = computed(() => {
  const count = Number(props.product.viewed_count ?? 0)
  return count > 0 ? `${count} people viewed in 72 hours` : ''
})

// 评分口径（2026-11-27）：搜索/推荐/CMS 接口返回 rating_average（十进制字符串）
// 与 rating_count（整数）。旧绑定 review_count 在真实接口数据上恒为 undefined，
// 导致卡片显示「(0)」。数量缺失或为 0 时不显示括号数字，绝不用 0 顶替；无评分
// 商品 rating_average 为 null，星级整行也不渲染。
const ratingValue = computed(() =>
  Number(props.product.rating_average ?? props.product.rating ?? 0),
)
// 评价数仍随评分行语义保留在 payload 上（ADR-0003 后卡片不展示评价数，
// 真站展示的是已售件数）；字段留给未来需要时使用。
const showRatingStars = computed(
  // ADR-0003（2026-11-27）：全站卡片显示评分行（真站楼层卡/营销页卡都有评分），
  // 不再限定 rank===0；无评分商品整行不渲染。
  () => props.showRating && ratingValue.value > 0,
)

// 已售快照（SpuDetail.sale_amount，如 "1.5k+"/"60+"）。
// 2026-12-03（批次5）：与详情页/店铺页共用 utils/saleLabel 的同一口径——
// 同一商品在卡片与 PDP 上得到同一个串；没有数据时为空串、整段不渲染，
// 不再出现「卡片不渲染 / 店铺 0 / 详情 27k+」三套口径。
const soldAmount = computed(() =>
  soldDisplayLabel(props.product.sold_amount),
)
const showSold = computed(() => Boolean(soldAmount.value))

const badge = computed(() => {
  // Marketing labels (新客福利/优惠x%/送达/满减/自营) never render (req 5-6);
  // delivery-estimate and discount/promotion labels are suppressed by the
  // display rules too (2026-11-03 / 2026-11-25).
  // 频道楼层走零售价口径时连促销标签也不渲染（用户明确：不显示 Promo 标签）。
  if (props.useRetailPrice) return ''
  const label = props.product.badge
  if (!label || isDeliveryLabel(label) || isPromoLabel(label)) return ''
  return label
})

// Wishlist heart: session-backed, optimistic, and shared across every card.
const spuPublicId = computed(() =>
  String(props.product.spu_public_id || props.product.public_id || ''),
)
const { isFavourite, isPending, ensureLoaded, toggle } = useWishlist()
const wishlisted = computed(() => isFavourite(spuPublicId.value))
const wishPending = computed(() => isPending(spuPublicId.value))

onMounted(() => {
  ensureLoaded()
})

function toggleWishlist() {
  return toggle(spuPublicId.value)
}

// 卡片【+】加购（2026-11-28 用户口径）：原来是跳详情页的 NuxtLink，现在直接
// 加入购物车、**不跳转**。2026-11-29 修正：优先用后端算好的
// ``cart_offer_public_id``（与卡片显示价 family_max_price 同口径），这样
// 「卡上 $17.99、购物车 $16.99」的口径差消失；字段为空（后端没解析到可购
// Offer）时才回退 ``spu_public_id``，由后端按当前市场最低价 ACTIVE Offer 处理。
// 状态机：idle → adding（禁用、「加入中」）→ added（✓，1.5s 回落 idle）；
// 失败回 idle 并 toast（白名单拦截用既有 gate 文案，其它用通用失败文案）。
// 用 useCartActions（只写不读）——每张卡都调 useCart() 会各自发一次
// key='cart' 的读请求，SSR 下每个子请求都会新建匿名购物车。
const cartOfferPublicId = computed(() => String(props.product.cart_offer_public_id || ''))
const { addItem } = useCartActions()
const { show: showToast } = useUiToast()
const addState = ref('idle')
let addTimer = null

async function addToCart() {
  if (!spuPublicId.value || addState.value === 'adding') return
  addState.value = 'adding'
  let response
  try {
    response = await addItem(
      cartOfferPublicId.value
        ? { offer_public_id: cartOfferPublicId.value }
        : { spu_public_id: spuPublicId.value },
      1,
    )
  } catch {
    response = null
  }
  if (addTimer) clearTimeout(addTimer)
  if (response && !response.error) {
    addState.value = 'added'
    addTimer = setTimeout(() => {
      addState.value = 'idle'
    }, 1500)
    return
  }
  addState.value = 'idle'
  const code = response?.error?.code
  // 2026-12-03（用户口径）：非白名单统一提示「国家业务尚未开放」这一句，
  // 与商品详情页的拦截弹窗保持一致；不要再单独用白名单专属文案。
  showToast(
    code === 'NOT_WHITELISTED' ? t('gate.message') : t('product.addToCartFailed'),
    {
      type: 'error',
    },
  )
}

onBeforeUnmount(() => {
  if (addTimer) clearTimeout(addTimer)
})
</script>

<template>
  <article class="product-card">
    <span v-if="props.rank > 0" class="product-card__rank">{{ props.rank }}</span>
    <button
      class="product-card__wish"
      :class="{ 'product-card__wish--active': wishlisted }"
      type="button"
      :aria-label="wishlisted ? t('product.removeFromWishlist') : t('product.addToWishlist')"
      :aria-pressed="wishlisted"
      :disabled="wishPending"
      @click.stop.prevent="toggleWishlist"
    >
      <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true">
        <path
          d="M12 20.3 4.8 13a4.9 4.9 0 0 1 0-7 4.9 4.9 0 0 1 7 0l.2.2.2-.2a4.9 4.9 0 0 1 7 0 4.9 4.9 0 0 1 0 7L12 20.3Z"
          :fill="wishlisted ? 'currentColor' : 'none'"
          stroke="currentColor"
          stroke-width="1.6"
        />
      </svg>
    </button>
    <NuxtLink class="product-card__media" :to="href" tabindex="-1" aria-hidden="true">
      <img v-if="image" :src="image" alt="" loading="lazy" />
      <BaseSkeleton v-else variant="block" />
    </NuxtLink>
    <div class="product-card__body">
      <p v-if="props.showBrand && brand" class="product-card__brand">{{ brand }}</p>
      <h3 class="product-card__title">
        <NuxtLink class="product-card__title-link" :to="href">{{ props.product.title }}</NuxtLink>
      </h3>
      <p v-if="viewed" class="product-card__viewed">{{ viewed }}</p>
      <div v-if="showRatingStars || showSold" class="product-card__rating-row">
        <span v-if="showRatingStars" class="product-card__star" aria-hidden="true">
          <svg viewBox="0 0 24 24" width="12" height="12">
            <path
              d="M12 2.6l2.9 6 6.6.9-4.8 4.6 1.2 6.5L12 17.5l-5.9 3.1 1.2-6.5L2.5 9.5l6.6-.9z"
              fill="currentColor"
            />
          </svg>
        </span>
        <span v-if="showRatingStars" class="product-card__rating-value">{{
          ratingValue.toFixed(1)
        }}</span>
        <span
          v-if="showRatingStars && showSold"
          class="product-card__rating-divider"
          aria-hidden="true"
        ></span>
        <span v-if="showSold" class="product-card__sold">{{
          t('product.soldCount', { n: soldAmount })
        }}</span>
      </div>
      <div class="product-card__footer">
        <p
          v-if="price"
          class="product-card__price"
          :class="{ 'product-card__price--discount': Boolean(originalPrice) }"
        >
          {{ price }}
          <s v-if="originalPrice" class="product-card__price-original">{{ originalPrice }}</s>
        </p>
        <span v-if="badge" class="product-card__badge">{{ badge }}</span>
      </div>
      <!-- 2026-12-03：恢复自营徽标行（图标 + 文案），【+】加购保持在行右端。 -->
      <div
        class="product-card__actions"
        :class="{ 'product-card__actions--self': showSelfOperated }"
      >
        <span v-if="showSelfOperated" class="product-card__self-operated-left">
          <img
            class="product-card__self-operated-icon"
            src="/images/icons/sold-by-joybuy.png"
            alt=""
            loading="lazy"
          />
          <span>{{ t('product.soldByJoybuy') }}</span>
        </span>
        <button
          class="product-card__add"
          :class="{
            'product-card__add--busy': addState === 'adding',
            'product-card__add--done': addState === 'added',
          }"
          type="button"
          :disabled="addState === 'adding'"
          :aria-label="t('detail.addToCart')"
          @click.stop.prevent="addToCart"
        >
          <span v-if="addState === 'adding'" class="product-card__add-label">
            {{ t('product.addingToCart') }}
          </span>
          <svg
            v-else-if="addState === 'added'"
            viewBox="0 0 24 24"
            width="18"
            height="18"
            aria-hidden="true"
          >
            <path d="M9.6 17.4 4.8 12.6l1.6-1.6 3.2 3.2 8-8 1.6 1.6-9.6 9.6Z" fill="currentColor" />
          </svg>
          <svg v-else viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">
            <path d="M11 5h2v6h6v2h-6v6h-2v-6H5v-2h6V5Z" fill="currentColor" />
          </svg>
        </button>
      </div>
    </div>
  </article>
</template>

<style scoped>
/* Card: white, 12px radius; the image sits flush at the top and the text
 * block is inset by the real site's 6px. */
.product-card {
  position: relative;
  display: flex;
  flex-direction: column;
  height: 100%;
  border-radius: 12px;
  background: var(--colour-surface);
  overflow: hidden;
}

.product-card__rank {
  position: absolute;
  top: 0;
  left: 0;
  z-index: 1;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  border-radius: 8px 0;
  background: #e4e6eb;
  color: var(--colour-text);
  font-size: 1.125rem;
  font-weight: var(--font-weight-regular);
}

.product-card__wish {
  position: absolute;
  top: var(--space-2);
  right: var(--space-2);
  z-index: 1;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: var(--colour-text-secondary);
  cursor: pointer;
}

.product-card__wish:hover {
  background: var(--colour-hover);
}

.product-card__wish--active {
  color: var(--colour-accent);
}

.product-card__wish:disabled {
  cursor: progress;
  opacity: 0.65;
}

.product-card__media {
  display: block;
  flex-shrink: 0;
}

/* Image area bg #F5F5F5; multiply blend turns baked-in white backgrounds
 * into the same grey while transparent images show it through directly. */
.product-card__media {
  /* The grey area itself must be rounded on all four corners (the img is
   * rounded too, so no square grey corners peek out anywhere). */
  background: #f5f5f5;
  border-radius: 12px;
}

.product-card__media img,
.product-card__media :deep(*) {
  display: block;
  width: 100%;
  aspect-ratio: 1;
  object-fit: cover;
  /* Real card: the image carries its own 12px radius on all four corners. */
  border-radius: 12px;
  mix-blend-mode: multiply;
}

.product-card__body {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  padding: var(--space-2) 6px 6px;
  flex: 1;
}

.product-card__brand {
  margin: 0;
  overflow: visible;

  white-space: normal;
  font-size: var(--font-size-md);
  font-weight: var(--font-weight-bold);
  color: var(--colour-text);
  word-break: break-word;
}

/* Two-line clamp with ellipsis (real card: 16px/500, 22px line height).
 * 标题最多 2 行、超出用省略号（DOM 里保留全文，只做视觉截断）；min-height
 * 44 = 2×22，让 1 行标题的卡片与 2 行卡等高、网格不错位。 */
.product-card__title {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
  min-height: 44px;
  margin: 0;
  font-size: 16px;
  font-weight: var(--font-weight-medium);
  line-height: 22px;
  color: #1a1a1a;
  word-break: break-word;
}

.product-card__title-link {
  text-decoration: none;
  color: inherit;
}

.product-card__viewed {
  margin: 0;
  color: var(--colour-muted);
  font-size: 13px;
}

/* 评分 | 已售行（真站 starRating 实测 2026-11-27）：黑色单星 + 数值 + 灰色竖线
 * + 已售，全行 14px / 行高 20 / #1A1A1A。 */
.product-card__rating-row {
  display: flex;
  align-items: center;
  gap: 4px;
  min-height: 20px;
  margin-top: 2px;
  color: var(--colour-text, #1a1a1a);
  font-size: 14px;
  line-height: 20px;
}

.product-card__star {
  display: inline-flex;
  color: var(--colour-text, #1a1a1a);
}

.product-card__rating-value {
  font-weight: var(--font-weight-medium, 500);
}

/* 评分与已售之间的灰色竖线（真站为分隔 SVG，这里用等价细线）。 */
.product-card__rating-divider {
  width: 1px;
  height: 12px;
  margin: 0 4px;
  background: var(--colour-border, #d5d5d5);
}

.product-card__sold {
  color: var(--colour-text, #1a1a1a);
}

/* 卡片底部动作行：自营徽标（图标 + 文案）在左，【+】加购在右。 */
.product-card__actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: var(--space-2);
  margin-top: 4px;
}

.product-card__actions--self {
  justify-content: space-between;
}

.product-card__self-operated-left {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  color: var(--colour-text, #1a1a1a);
  font-size: 14px;
  font-weight: var(--font-weight-medium, 500);
}

.product-card__self-operated-icon {
  width: 18px;
  height: 18px;
  object-fit: contain;
  flex-shrink: 0;
}

.product-card__footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  margin-top: auto;
  padding-top: var(--space-2);
}

.product-card__price {
  color: #1a1a1a;
  font-size: 1.125rem;
  font-weight: var(--font-weight-bold);
}

/* 折扣卡：现价红、原价划线（真站 18/700/24 + 14/500/20 line-through）。 */
.product-card__price--discount {
  color: #e1251b;
}

.product-card__price-original {
  margin-left: 6px;
  font-size: 14px;
  font-weight: 500;
  line-height: 20px;
  color: var(--colour-text-secondary);
}

.product-card__badge {
  padding: 0 var(--space-2);
  border-radius: var(--radius-pill);
  background: var(--colour-surface-muted);
  color: var(--colour-text-secondary);
  font-size: var(--font-size-xs);
}

.product-card__add {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  flex-shrink: 0;
  border: 0;
  border-radius: 50%;
  background: var(--colour-surface-soft);
  color: var(--colour-text);
  cursor: pointer;
  padding: 0;
  font: inherit;
}

.product-card__add:hover {
  background: var(--colour-hover);
}

/* 加入中：圆形按钮临时变成胶囊显示「加入中」，宽度随文案自适应。 */
.product-card__add--busy {
  width: auto;
  min-width: 40px;
  padding: 0 var(--space-2);
  border-radius: var(--radius-pill);
  cursor: progress;
  opacity: 0.8;
}

.product-card__add-label {
  font-size: var(--font-size-xs);
  font-weight: var(--font-weight-medium);
  white-space: nowrap;
}

/* 成功：1.5s 的 ✓ 反馈（绿色），之后回落【+】。 */
.product-card__add--done {
  background: var(--colour-success-soft);
  color: var(--colour-success);
}
</style>
