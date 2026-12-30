import secrets
import string
from datetime import timedelta
from decimal import Decimal, ROUND_CEILING
from uuid import uuid4
from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.contrib.postgres.indexes import GinIndex
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from api.utils.image_resize import resize_image_field


def _gen_referral_code():
    chars = string.ascii_uppercase + string.digits
    while True:
        code = ''.join(secrets.choice(chars) for _ in range(8))
        if not User.objects.filter(referral_code=code).exists():
            return code


def apply_discount(base_price: Decimal, discount) -> Decimal:
    """Applies an active `Discount` row (or None) to a base price — shared
    by Product.effective_price and ProductVariant.effective_price so a
    variant's price_override still gets the product's active discount
    applied on top, the same way the product's own unit_price does."""
    if discount is None:
        return base_price
    if discount.discount_type == 'PERCENTAGE':
        return (base_price * (1 - discount.discount_value / 100)).quantize(Decimal('0.01'))
    if discount.discount_type == 'FLAT':
        return max(Decimal('0'), base_price - discount.discount_value)
    return base_price


# ─── Base ─────────────────────────────────────────────────────────────────────

class BaseModel(models.Model):
    id         = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


# ─── Accounts ─────────────────────────────────────────────────────────────────

class Permission(BaseModel):
    """Fixed, code-defined catalog of module+action permission keys — not admin-creatable."""
    # 'delete' is deliberately not a grantable action — resources are managed
    # via view/create/edit only; only the ADMIN superuser bypass can delete.
    ACTIONS = [
        ('view',   'View'),
        ('create', 'Create'),
        ('edit',   'Edit'),
    ]
    id       = models.BigAutoField(primary_key=True)
    module   = models.CharField(max_length=50)
    action   = models.CharField(max_length=10, choices=ACTIONS)
    label_bn = models.CharField(max_length=100)
    label_en = models.CharField(max_length=100)

    class Meta:
        unique_together = ('module', 'action')
        ordering = ['module', 'action']

    def __str__(self):
        return f'{self.module}.{self.action}'


class Role(BaseModel):
    """Admin-creatable staff role. The 4 seeded system roles (code set, is_system=True)
    replace the old fixed ROLE_CHOICES enum; ADMIN bypasses the permissions M2M entirely
    (see api/permissions.py has_permission()) and is never editable."""
    id          = models.BigAutoField(primary_key=True)
    name_bn     = models.CharField(max_length=100)
    name_en     = models.CharField(max_length=100)
    code        = models.CharField(max_length=20, null=True, blank=True, unique=True)
    is_system   = models.BooleanField(default=False)
    permissions = models.ManyToManyField(Permission, blank=True, related_name='roles')

    class Meta:
        ordering = ['name_bn']

    def __str__(self):
        return self.name_bn or self.name_en


class UserManager(BaseUserManager):
    def create_user(self, email=None, phone=None, password=None, **extra):
        if not email and not phone:
            raise ValueError('Email or phone is required')
        user = self.model(email=self.normalize_email(email) if email else None, phone=phone, **extra)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, phone, password=None, **extra):
        if 'role' not in extra:
            extra['role'] = Role.objects.get(code='ADMIN')
        extra.setdefault('is_staff', True)
        extra.setdefault('is_superuser', True)
        return self.create_user(email, phone, password, **extra)


class User(AbstractUser):
    id                 = models.BigAutoField(primary_key=True)
    username           = None
    # Nullable — registration only requires one of email/phone, not both
    # (see RegisterSerializer). unique=True still holds across non-null
    # values; multiple NULLs are allowed by both Postgres and MySQL.
    email              = models.EmailField(unique=True, null=True, blank=True)
    phone              = models.CharField(max_length=15, unique=True, null=True, blank=True)
    # Set only for accounts created via Facebook Login for Business (see
    # auth_views.facebook_login) — that product can't grant the `email`
    # permission at all (it's scoped to business-asset access, not personal
    # profile data), so those accounts have no email to key get_or_create on
    # and need this instead to recognize a returning user on their next login.
    facebook_id        = models.CharField(max_length=50, unique=True, null=True, blank=True)
    role               = models.ForeignKey(Role, on_delete=models.PROTECT, related_name='users')
    preferred_language = models.CharField(
        max_length=5,
        choices=[('bn', 'বাংলা'), ('en', 'English')],
        default='bn',
    )
    referral_code = models.CharField(max_length=8, unique=True, blank=True)
    referred_by   = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='referrals',
    )
    is_active   = models.BooleanField(default=True)
    date_joined = models.DateTimeField(auto_now_add=True)
    # Set once at signup from the X-Client-Platform header (same header
    # cart_views.py/guest_views.py already read to tag SalesOrder.source) —
    # tells the admin panel whether this account was created through the
    # mobile app or the website. Pre-existing accounts default to WEBSITE.
    registered_via = models.CharField(
        max_length=10,
        choices=[('WEBSITE', 'Website'), ('MOBILE_APP', 'Mobile App')],
        default='WEBSITE',
    )
    # Stamped once at signup (_oauth_login_or_create / RegisterSerializer.create)
    # and never touched again — unlike facebook_id, which can get added to an
    # existing account later if they link Facebook after signing up another
    # way, this is purely "how the account was originally created."
    signup_provider = models.CharField(
        max_length=10,
        choices=[('MANUAL', 'Manual'), ('GOOGLE', 'Google'), ('FACEBOOK', 'Facebook')],
        default='MANUAL',
    )

    USERNAME_FIELD  = 'email'
    REQUIRED_FIELDS = ['phone']
    objects         = UserManager()

    def save(self, *args, **kwargs):
        if not self.referral_code:
            self.referral_code = _gen_referral_code()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.email or self.phone or f'user-{self.id}'


class Profile(models.Model):
    user         = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    full_name_bn = models.CharField(max_length=200, blank=True)
    full_name_en = models.CharField(max_length=200, blank=True)
    avatar       = models.CharField(max_length=500, blank=True)
    address_bn   = models.TextField(blank=True)
    address_en   = models.TextField(blank=True)
    district     = models.CharField(max_length=100, blank=True)
    thana        = models.CharField(max_length=100, blank=True)
    post_code         = models.CharField(max_length=10, blank=True)
    cashback_balance  = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    notify_marketing     = models.BooleanField(default=True)
    notify_new_product   = models.BooleanField(default=True)
    notify_new_package   = models.BooleanField(default=True)
    notify_offers        = models.BooleanField(default=True)

    created_at        = models.DateTimeField(auto_now_add=True)
    updated_at        = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.full_name_bn or self.full_name_en}'


# ─── Products ─────────────────────────────────────────────────────────────────

class Category(BaseModel):
    id        = models.BigAutoField(primary_key=True)
    name_bn   = models.CharField(max_length=200)
    name_en   = models.CharField(max_length=200)
    slug      = models.SlugField(unique=True)
    parent    = models.ForeignKey('self', null=True, blank=True, on_delete=models.SET_NULL, related_name='children')
    icon      = models.CharField(max_length=100, blank=True)
    order     = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    # SEO / content
    seo_title_bn        = models.CharField(max_length=70, blank=True, default='')
    seo_title_en         = models.CharField(max_length=70, blank=True, default='')
    meta_description_bn = models.CharField(max_length=170, blank=True, default='')
    meta_description_en  = models.CharField(max_length=170, blank=True, default='')
    description_bn       = models.TextField(blank=True, default='')
    description_en       = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['order', 'name_bn']

    def __str__(self):
        return self.name_bn or self.name_en


class Brand(BaseModel):
    id        = models.BigAutoField(primary_key=True)
    name_bn   = models.CharField(max_length=200)
    name_en   = models.CharField(max_length=200)
    slug      = models.SlugField(unique=True)
    logo      = models.ImageField(upload_to='brands/', blank=True, null=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name_bn']

    def __str__(self):
        return self.name_bn or self.name_en


class Supplier(BaseModel):
    name_bn   = models.CharField(max_length=200)
    name_en   = models.CharField(max_length=200, blank=True)
    phone     = models.CharField(max_length=15, blank=True)
    address   = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name_bn']

    def __str__(self):
        return self.name_bn or self.name_en


PRODUCT_BADGES = ['new', 'trendy', 'flash_sale']


class Product(BaseModel):
    id             = models.BigAutoField(primary_key=True)
    name_bn        = models.CharField(max_length=300)
    name_en        = models.CharField(max_length=300)
    slug           = models.SlugField(max_length=320, unique=True, null=True, blank=True)
    description_bn = models.TextField(blank=True)
    description_en = models.TextField(blank=True)
    sku            = models.CharField(max_length=100, unique=True)
    category       = models.ForeignKey(Category, on_delete=models.PROTECT, related_name='products')
    brand          = models.ForeignKey('Brand', null=True, blank=True, on_delete=models.SET_NULL, related_name='products')
    unit_price     = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    cost_price     = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    unit_bn        = models.CharField(max_length=50, default='পিস')
    unit_en        = models.CharField(max_length=50, default='piece')
    # Per-unit weight — used to estimate an order's total shipping weight at
    # checkout (see CheckoutService/GuestCheckoutService), which then feeds
    # DeliveryCharge.charge_for()'s weight-bracket lookup. Null/blank means
    # "not weighed yet" and contributes 0kg to that estimate, same as today
    # if no product on the site has a weight set at all.
    weight_kg        = models.DecimalField(max_digits=8, decimal_places=3, null=True, blank=True)
    is_package       = models.BooleanField(default=False)
    # Which attribute type (if any) this product's photos are grouped by —
    # almost always Color, but a product with no color at all (e.g. a
    # weight-only packaging-size product) can point this at a different
    # type instead. Null = no color-swatch-style gallery grouping, images
    # just show in `order`. See ProductImage.visual_value.
    visual_attribute_type = models.ForeignKey(
        'VariantAttributeType', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )
    discount_type    = models.CharField(
        max_length=12,
        choices=[('NONE', 'None'), ('PERCENTAGE', 'Percentage'), ('FLAT', 'Flat')],
        default='NONE',
    )
    discount_value   = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    is_active        = models.BooleanField(default=True)
    # Stock level the last QR sticker print run covered — the bulk QR
    # listing page (frontend AllProductQrCodes.tsx) suggests printing only
    # stock_on_hand - qr_printed_count more stickers next time, instead of
    # the full current stock, so a restock or a newly-added product doesn't
    # mean reprinting labels for units already stickered. Updated via
    # mark_qr_printed, never by ordinary product saves.
    qr_printed_count = models.PositiveIntegerField(default=0)

    # SEO
    seo_title_bn         = models.CharField(max_length=70, blank=True, default='')
    seo_title_en         = models.CharField(max_length=70, blank=True, default='')
    meta_description_bn  = models.CharField(max_length=170, blank=True, default='')
    meta_description_en  = models.CharField(max_length=170, blank=True, default='')
    focus_keyword        = models.CharField(max_length=150, blank=True, default='')
    canonical_url        = models.URLField(max_length=500, blank=True, default='')

    # Merchandising badges (see PRODUCT_BADGES) — set directly by the admin on
    # the product form, not computed/derived, so they stay exactly as intended
    # until changed. A list since a product can carry more than one badge.
    badges = models.JSONField(default=list, blank=True)
    # One dedicated timestamp column per time-boxed badge (plain
    # DateTimeFields, not a JSON blob, so BADGE_WINDOW comparisons are a
    # normal indexed `__gte` lookup at the DB level — see
    # ProductService.list_products/_personalize_ordering) — each stamped the
    # moment its badge transitions from absent to present (see save()
    # below), NOT touched by unrelated saves (price, stock, etc. with the
    # badge already present). A badge is only honored (shown/ranked) for
    # BADGE_WINDOW after being set, not forever, so it doesn't lose meaning
    # on old stock the admin just never got around to un-tagging. Admins who
    # want to refresh an expired badge just toggle it off and back on.
    new_badge_set_at        = models.DateTimeField(null=True, blank=True)
    trendy_badge_set_at     = models.DateTimeField(null=True, blank=True)
    flash_sale_badge_set_at = models.DateTimeField(null=True, blank=True)

    BADGE_TIMESTAMP_FIELDS = {
        'new': 'new_badge_set_at',
        'trendy': 'trendy_badge_set_at',
        'flash_sale': 'flash_sale_badge_set_at',
    }
    BADGE_WINDOW = timedelta(weeks=2)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            # Matches Meta.ordering — the catalog's default sort (and the
            # personalized-ordering tiebreak), otherwise a full sequential
            # scan + sort on every list page load as the table grows.
            models.Index(fields=['-created_at']),
            # `category`/`brand` are ForeignKeys, which Django already
            # indexes automatically — only `is_active` (a plain boolean,
            # filtered on almost every list_products call) needs one here.
            models.Index(fields=['is_active']),
            # Badge timestamp fields — filtered with `__gte` on every
            # homepage New/Trendy/Flash Sale rail (see
            # ProductService.list_products/BADGE_WINDOW).
            models.Index(fields=['new_badge_set_at']),
            models.Index(fields=['trendy_badge_set_at']),
            models.Index(fields=['flash_sale_badge_set_at']),
            # `badges__contains=[...]` on the same rails.
            GinIndex(fields=['badges']),
            # Product search is `icontains`, which a plain btree index can't
            # accelerate — needs pg_trgm (enabled via migration) + GIN.
            GinIndex(fields=['name_bn'], name='product_name_bn_trgm', opclasses=['gin_trgm_ops']),
            GinIndex(fields=['name_en'], name='product_name_en_trgm', opclasses=['gin_trgm_ops']),
            GinIndex(fields=['sku'], name='product_sku_trgm', opclasses=['gin_trgm_ops']),
        ]

    def __str__(self):
        return f'{self.name_bn} ({self.sku})'

    def save(self, *args, **kwargs):
        if not self.slug:
            from django.utils.text import slugify
            base = slugify(self.name_en) or slugify(self.name_bn, allow_unicode=True) or 'product'
            slug = base
            n = 1
            while Product.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                n += 1
                slug = f'{base}-{n}'
            self.slug = slug

        # Time-boxed badge timestamps: each badge in BADGE_TIMESTAMP_FIELDS
        # only gets (re)stamped the moment IT transitions from absent to
        # present — a save that merely keeps a badge already present
        # (editing price, stock, etc. with badges untouched) must NOT push
        # its window out, or it would never expire on a product the admin
        # keeps editing for unrelated reasons. Admins who want to refresh an
        # expired badge just toggle it off and back on in the badge picker.
        current = self.badges or []
        had_before = (
            Product.objects.filter(pk=self.pk).values_list('badges', flat=True).first()
            if self.pk else None
        ) or []
        now = timezone.now()
        for badge, field in self.BADGE_TIMESTAMP_FIELDS.items():
            if badge in current:
                if badge not in had_before:
                    setattr(self, field, now)
            else:
                setattr(self, field, None)

        super().save(*args, **kwargs)

    def badge_active(self, badge: str) -> bool:
        field = self.BADGE_TIMESTAMP_FIELDS.get(badge)
        set_at = getattr(self, field, None) if field else None
        return bool(set_at) and timezone.now() - set_at < self.BADGE_WINDOW

    def effective_badges(self) -> list:
        """`badges` as customer-facing code should actually honor — each
        time-boxed badge dropped once its 2-week window has elapsed,
        everything else passed through unchanged. Admin-side (BadgePicker)
        still reads the raw `badges` field as-is, so the admin's original
        toggle choice isn't silently rewritten — only the public-facing
        effect expires."""
        return [
            b for b in (self.badges or [])
            if b not in self.BADGE_TIMESTAMP_FIELDS or self.badge_active(b)
        ]

    def _active_discount(self):
        today = timezone.now().date()
        qs = (
            self.discounts
            .filter(is_active=True)
            .filter(models.Q(start_date__isnull=True) | models.Q(start_date__lte=today))
            .filter(models.Q(end_date__isnull=True) | models.Q(end_date__gte=today))
        )
        # `_channel` isn't a model field — it's set as a plain instance
        # attribute by request-aware callers (serializers/services that
        # already know MOBILE_APP vs WEBSITE from X-Client-Platform) right
        # before reading effective_price/original_price, mirroring how
        # PromoCode.scope is gated by an explicit `source` param. Left unset,
        # every Discount matches regardless of scope — the pre-scope
        # behavior, for call sites with no channel context (admin previews,
        # invoices, reports).
        channel = getattr(self, '_channel', None)
        if channel:
            qs = qs.filter(models.Q(scope='BOTH') | models.Q(scope=channel))
        return qs.order_by('-created_at').first()

    def has_free_delivery(self) -> bool:
        """True when this product's current active discount (same one
        effective_price reads — see _active_discount, including its
        channel/scope and date-range gating) also grants free delivery.
        Not a separate standing product flag: a discount combining a price
        cut with free delivery needs both discount_value and
        free_delivery=True on the SAME Discount row, since only the single
        most-recent active discount is ever considered."""
        d = self._active_discount()
        return bool(d and d.free_delivery)

    def _fallback_base_price(self) -> Decimal:
        """A product's own unit_price is meaningless once pricing has moved
        onto its variants (price_override per variant, unit_price often
        left at 0) — mirrors ProductVariant.effective_price's own fallback
        (price_override if set, else product.unit_price) so the product-level
        price shown in admin lists/pickers isn't a flat ৳0 for a
        variant-priced product. Uses the cheapest active variant's price as
        the representative "starting from" figure.
        Named distinctly from the `_base_price` SQL annotation in
        ProductService._with_effective_price — an annotated queryset sets
        `_base_price` as a plain Decimal attribute on each instance, which
        would otherwise silently shadow a same-named method here and break
        every call with "'decimal.Decimal' object is not callable"."""
        if not self.is_package:
            overridden = [
                v.price_override for v in self.variants.all()
                if v.is_active and v.price_override is not None
            ]
            if overridden:
                return min(overridden)
        return self.unit_price

    @property
    def effective_price(self) -> Decimal:
        # ProductService.list_products annotates `_effective_price` via a
        # correlated subquery so a list page doesn't run this discount
        # lookup once per row — use it when present instead of re-querying.
        annotated = getattr(self, '_effective_price', None)
        if annotated is not None:
            return annotated
        return apply_discount(self._fallback_base_price(), self._active_discount())

    @property
    def original_price(self) -> Decimal:
        """For packages: sum of component unit_prices. For variant-priced
        products: cheapest active variant's price. For regular products:
        unit_price."""
        if self.is_package:
            total = sum(
                (item.component.unit_price * item.quantity
                 for item in self.package_items.select_related('component').all()),
                Decimal('0'),
            )
            return total if total > 0 else self.unit_price
        return self._fallback_base_price()

    @property
    def stock_on_hand(self) -> Decimal:
        if self.is_package:
            # Package stock = max whole packages assembable from component
            # stock. Packages cannot have their own variants (see
            # ProductVariant) — this recursion only ever reads a
            # component's stock_on_hand, which is itself variant-aware
            # below when that component has variants.
            items = self.package_items.select_related('component').all()
            if not items.exists():
                return Decimal('0')
            available = []
            for item in items:
                if item.quantity > 0:
                    available.append(item.component.stock_on_hand // item.quantity)
            return min(available) if available else Decimal('0')

        # ProductService.list_products annotates `_stock_on_hand` via a
        # correlated subquery so a list page doesn't run this aggregate once
        # per row — use it when present instead of re-querying. Every
        # StockMovement still FKs to its parent Product even when it also
        # has a `variant` set, so this single aggregate already sums across
        # all of a variant-bearing product's variants too — no separate
        # per-variant branch needed (and no extra query defeating the
        # annotation fast path for variant-bearing products).
        annotated = getattr(self, '_stock_on_hand', None)
        if annotated is not None:
            return annotated
        from django.db.models import Sum
        result = self.stock_movements.aggregate(total=Sum('quantity'))
        return result['total'] or Decimal('0')

    def resolve_color_variant(self, color_bn: str = '', color_en: str = ''):
        """Transitional bridge: today's cart/checkout API still takes a
        plain color_bn/color_en string (the pre-variant UI hasn't been
        rewritten yet — that's phase 3). Looks up the ProductVariant whose
        sole/Color attribute value matches, so new variant-aware stock
        still gets hit under the old string-based contract. Returns None
        for a non-variant product or an unmatched/blank color."""
        if not color_bn and not color_en:
            return None
        qs = self.variants.filter(attribute_values__attribute_value__attribute_type__code='color')
        if color_bn:
            qs = qs.filter(attribute_values__attribute_value__value_bn=color_bn)
        if color_en:
            qs = qs.filter(attribute_values__attribute_value__value_en=color_en)
        return qs.first()


class VariantAttributeType(BaseModel):
    """A kind of product variation — Color, Size, Weight, etc. Admin-
    manageable: adding a new type (e.g. "Weight") later is a data row, not
    a schema change. Seeded with Color and Size; see migration."""
    name_bn = models.CharField(max_length=40)
    name_en = models.CharField(max_length=40)
    code    = models.SlugField(unique=True)  # 'color', 'size' — stable key, not translated
    # Only Color is bilingual today — size/weight-style values ("M", "250g")
    # read the same in both languages. Per-type, not hardcoded per name, so
    # a future type can opt in if it genuinely needs translated values.
    has_bilingual_values = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name_en']

    def __str__(self):
        return self.name_en


class VariantAttributeValue(BaseModel):
    """The reusable library: Color→Red, Color→Blue, Size→M, Weight→250g.
    Typed once, selectable on every product afterward — new values are
    created inline the first time an admin types one that doesn't exist."""
    attribute_type = models.ForeignKey(VariantAttributeType, on_delete=models.PROTECT, related_name='values')
    value_bn = models.CharField(max_length=40, blank=True, default='')  # only used when attribute_type.has_bilingual_values
    value_en = models.CharField(max_length=40)
    is_active = models.BooleanField(default=True)

    class Meta:
        unique_together = [['attribute_type', 'value_en']]
        ordering = ['value_en']

    def __str__(self):
        return self.value_en

    def label(self, is_bn: bool) -> str:
        return (self.value_bn or self.value_en) if is_bn else (self.value_en or self.value_bn)


class ProductVariant(BaseModel):
    """One specific sellable combination of attribute values for a product
    (e.g. "Red, M") — its own stock ledger and optional price override.
    Which attribute types it varies by is NOT fixed columns here; it's
    whatever ProductVariantValue rows exist for it, so a product can vary
    by Color+Size, or Weight alone, or any combination, with no schema
    change between those cases."""
    id             = models.BigAutoField(primary_key=True)
    product        = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='variants')
    sku_suffix     = models.CharField(max_length=20, blank=True, default='')
    price_override = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    is_active      = models.BooleanField(default=True)
    # See Product.qr_printed_count — same purpose, tracked per variant since
    # each variant gets its own QR sticker and its own stock count.
    qr_printed_count = models.PositiveIntegerField(default=0)
    # The variant's pre-bigint-migration UUID primary key (migration 0148
    # dropped it outright). Variant QR stickers printed before that encode
    # `PG-VARIANT:<this uuid>`, so it's kept purely so those already-labelled
    # products still scan. Filled from a pre-migration backup by the
    # `backfill_variant_legacy_uuid` command; null for variants created
    # after the migration (their stickers use the bigint id).
    legacy_uuid      = models.UUIDField(null=True, blank=True, unique=True, editable=False)

    class Meta:
        # `id` is a tiebreaker, not the real sort key — variants created in
        # the same batch (bulk admin save, migration) can share the exact
        # same `created_at`, and Postgres doesn't guarantee a stable order
        # for ties. Without it, the storefront's per-variant explosion
        # (ProductService._explode_variants) could assign a different
        # variant to "the first card" on every single request, making the
        # customer land on a different color/size than the one they tapped.
        ordering = ['created_at', 'id']

    def label(self, is_bn: bool) -> str:
        """Composes a display string from this variant's attribute values,
        in a stable order — what gets snapshotted onto cart/order lines."""
        values = (
            self.attribute_values
            .select_related('attribute_value', 'attribute_value__attribute_type')
            .order_by('attribute_value__attribute_type__code')
        )
        return ', '.join(av.attribute_value.label(is_bn) for av in values)

    @property
    def original_price(self) -> Decimal:
        """This variant's own pre-discount price — what an order line
        strikes through. Not Product.original_price, which for a
        variant-priced product is the *cheapest* variant's price and so
        would misstate (even invert) the discount on any other variant."""
        return self.price_override if self.price_override is not None else self.product.unit_price

    @property
    def effective_price(self) -> Decimal:
        return apply_discount(self.original_price, self.product._active_discount())

    @property
    def stock_on_hand(self) -> Decimal:
        annotated = getattr(self, '_stock_on_hand', None)
        if annotated is not None:
            return annotated
        from django.db.models import Sum
        result = self.stock_movements.aggregate(total=Sum('quantity'))
        return result['total'] or Decimal('0')


class ProductVariantValue(models.Model):
    """Join row: this variant's value for one attribute type. A variant
    with Color+Size has two of these; a weight-only variant has one."""
    id              = models.BigAutoField(primary_key=True)
    variant         = models.ForeignKey(ProductVariant, on_delete=models.CASCADE, related_name='attribute_values')
    attribute_value = models.ForeignKey(VariantAttributeValue, on_delete=models.PROTECT)

    class Meta:
        unique_together = [['variant', 'attribute_value']]


class ProductImage(BaseModel):
    id      = models.BigAutoField(primary_key=True)
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='images')
    image   = models.ImageField(upload_to='products/')
    alt_bn  = models.CharField(max_length=200, blank=True)
    alt_en  = models.CharField(max_length=200, blank=True)
    order   = models.PositiveIntegerField(default=0)
    # Which value of the product's visual_attribute_type this photo shows
    # (e.g. "Red") — lets the storefront group images into color swatches.
    # Display-only: doesn't affect stock/price. Null = untagged photo, just
    # shows in `order` like before this field existed.
    visual_value = models.ForeignKey(
        VariantAttributeValue, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )

    class Meta:
        ordering = ['order']

    def save(self, *args, **kwargs):
        # `_committed` is False only for a just-assigned, not-yet-uploaded
        # file — skips reprocessing (and thus a full decode+encode pass) on
        # every unrelated edit (reordering, alt text) to an image that's
        # already been resized.
        if self.image and not getattr(self.image, '_committed', True):
            resize_image_field(self.image)
        super().save(*args, **kwargs)


class ProductPackageItem(models.Model):
    id        = models.BigAutoField(primary_key=True)
    package   = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='package_items')
    component = models.ForeignKey(Product, on_delete=models.PROTECT, related_name='used_in_packages')
    quantity  = models.DecimalField(max_digits=10, decimal_places=3)
    # Pins this package item to one specific variant of the component (e.g.
    # "the Red/M version"), not just "N units of the component product"
    # ignoring which color/size. Null = today's behavior, deducts from the
    # component's combined stock across all its variants.
    component_variant = models.ForeignKey(
        ProductVariant, null=True, blank=True,
        on_delete=models.PROTECT, related_name='+',
    )

    class Meta:
        unique_together = [['package', 'component', 'component_variant']]

    def clean(self):
        if not self.package.is_package:
            raise ValidationError('package must have is_package=True')
        if self.component.is_package:
            raise ValidationError('Nested packages are not allowed')
        if self.component_variant and self.component_variant.product_id != self.component_id:
            raise ValidationError('component_variant must belong to component')


class StockMovement(models.Model):
    MOVEMENT_TYPES = [
        ('PURCHASE',        'ক্রয়'),
        ('SALE',            'বিক্রয়'),
        ('RETURN',          'ফেরত'),
        ('ADJUSTMENT',      'সমন্বয়'),
        ('SUPPLIER_RETURN', 'সরবরাহকারীকে ফেরত'),
    ]
    PAYMENT_METHODS = [
        ('CASH',   'নগদ'),
        ('CREDIT', 'বাকিতে'),
    ]

    id             = models.BigAutoField(primary_key=True)
    product        = models.ForeignKey(Product, on_delete=models.PROTECT, related_name='stock_movements')
    # Set only for variant-bearing products — this movement is against one
    # specific combination (e.g. Red/M), not the product's combined total.
    # Null = today's product-level behavior, untouched for every
    # non-variant product.
    variant        = models.ForeignKey(
        'ProductVariant', null=True, blank=True,
        on_delete=models.PROTECT, related_name='stock_movements',
    )
    movement_type  = models.CharField(max_length=20, choices=MOVEMENT_TYPES)
    quantity       = models.DecimalField(max_digits=12, decimal_places=3)
    unit_cost      = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    supplier       = models.ForeignKey('Supplier', null=True, blank=True, on_delete=models.SET_NULL)
    supplier_name  = models.CharField(max_length=200, blank=True)
    payment_method = models.CharField(max_length=10, choices=PAYMENT_METHODS, default='CASH')
    # Generic reference to whatever created this movement — order id, a
    # purchase's own journal entry id, etc. Not a real FK: the referenced
    # model varies, and some of those PKs are UUID while others (post
    # UUID->bigint migration) are bigint, so this has to stay a string.
    reference_id   = models.CharField(max_length=40, null=True, blank=True)
    note_bn        = models.TextField(blank=True)
    note_en        = models.TextField(blank=True)
    created_by     = models.ForeignKey(User, on_delete=models.PROTECT)
    # Not auto_now_add — a PURCHASE entry is often logged a day or more after
    # the actual buying happened, so the form lets the date be backdated.
    # Defaults to now when nothing is supplied, same as auto_now_add would.
    created_at     = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ['-created_at']
        # Backs the "cash/credit stock" correlated subquery on
        # list_products (one per product row) and the admin
        # purchase/supplier-return reports' movement_type + date-range
        # filters.
        indexes = [models.Index(fields=['product', 'movement_type', '-created_at'])]

    def clean(self):
        if self.variant and self.variant.product_id != self.product_id:
            raise ValidationError('variant must belong to product')
        if self.quantity < 0:
            target = self.variant if self.variant else self.product
            if target.stock_on_hand + self.quantity < 0:
                raise ValidationError({
                    'message_bn': 'পর্যাপ্ত স্টক নেই',
                    'message_en': 'Insufficient stock',
                })


# ─── Supplier Payments ───────────────────────────────────────────────────────

class SupplierPayment(BaseModel):
    supplier   = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name='payments')
    amount     = models.DecimalField(max_digits=12, decimal_places=2)
    paid_date  = models.DateField()
    note       = models.TextField(blank=True)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='supplier_payments')

    class Meta:
        ordering = ['-paid_date', '-created_at']

    def __str__(self):
        return f'{self.supplier.name_bn} — {self.amount} ({self.paid_date})'


# ─── Shipping Addresses ───────────────────────────────────────────────────────

class ShippingAddress(BaseModel):
    user         = models.ForeignKey(User, on_delete=models.CASCADE, related_name='shipping_addresses')
    label        = models.CharField(max_length=100, blank=True)
    full_name_bn = models.CharField(max_length=200)
    full_name_en = models.CharField(max_length=200, blank=True)
    phone        = models.CharField(max_length=15)
    address_bn   = models.TextField()
    address_en   = models.TextField(blank=True)
    district     = models.CharField(max_length=100, blank=True)
    thana        = models.CharField(max_length=100, blank=True)
    post_code    = models.CharField(max_length=10, blank=True)
    is_default   = models.BooleanField(default=False)

    class Meta:
        ordering = ['-is_default', '-created_at']

    def __str__(self):
        return f'{self.full_name_bn} — {self.address_bn[:40]}'

    def set_as_default(self):
        ShippingAddress.objects.filter(user=self.user, is_default=True).update(is_default=False)
        self.is_default = True
        self.save(update_fields=['is_default', 'updated_at'])


# ─── Cart ─────────────────────────────────────────────────────────────────────

class Cart(BaseModel):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='cart')

    def __str__(self):
        return f'Cart — {self.user.email}'


class CartItem(BaseModel):
    cart     = models.ForeignKey(Cart, on_delete=models.CASCADE, related_name='items')
    product  = models.ForeignKey(Product, on_delete=models.CASCADE)
    quantity = models.DecimalField(max_digits=10, decimal_places=3)
    # The specific variant picked (e.g. Red/M), when the product has any.
    # SET_NULL rather than CASCADE/PROTECT: a variant being deleted later
    # shouldn't destroy or block deleting someone's in-progress cart line —
    # the label snapshot below still shows what was picked.
    variant = models.ForeignKey(
        'ProductVariant', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )
    # Snapshot of ProductVariant.label() at add-time — not re-derived from
    # the variant later, so it can't change under the customer mid-cart.
    variant_label_bn = models.CharField(max_length=200, blank=True, default='')
    variant_label_en = models.CharField(max_length=200, blank=True, default='')

    class Meta:
        # NOT a DB unique_together: NULL variants would all be treated as
        # distinct by Postgres, allowing duplicate no-variant lines. Line
        # dedup (same product+variant = same line) is done in
        # cart_service.py at the application level instead.
        ordering = ['created_at']

    def __str__(self):
        return f'{self.product.name_bn} × {self.quantity}'


# ─── Orders ───────────────────────────────────────────────────────────────────

ORDER_STATUS = [
    ('PENDING',    'পেন্ডিং'),
    ('CONFIRMED',  'নিশ্চিত'),
    ('PACKED',     'প্যাক হয়েছে'),
    ('ASSIGNED',   'ডেলিভারিম্যান নির্ধারিত'),
    ('PICKED',     'পিকআপ হয়েছে'),
    # Courier-only waypoint — a rider has actually been handed the parcel
    # for the last-mile drop (Pathao's order.assigned-for-delivery webhook
    # event), a meaningfully different moment from the more generic
    # ON_THE_WAY ("in transit"/at a sorting hub). Couriers with no such
    # granular signal (Steadfast, self-delivery) skip straight past this to
    # ON_THE_WAY exactly as before — see ALLOWED_TRANSITIONS.
    ('RIDER_ASSIGNED', 'রাইডার নির্ধারিত হয়েছে'),
    ('ON_THE_WAY', 'পথে আছে'),
    ('DELIVERED',  'ডেলিভারি হয়েছে'),
    ('PARTIALLY_DELIVERED', 'আংশিক ডেলিভারি হয়েছে'),
    # The courier couldn't deliver (customer refused, paid only the delivery
    # charge, unreachable …) and is bringing the parcel back. Stock returns
    # only at RETURNED, once the parcel is actually back with us.
    ('RETURNING',  'ফেরত আসছে'),
    ('RETURNED',   'ফেরত'),
    ('EXCHANGED',  'বিনিময় হয়েছে'),
    ('CANCELLED',  'বাতিল'),
]

PAYMENT_METHOD_CHOICES = [
    ('COD',        'ক্যাশ অন ডেলিভারি'),
    ('SSLCOMMERZ', 'অনলাইন পেমেন্ট (SSLCommerz)'),
    ('BKASH',      'বিকাশ'),
    ('NAGAD',      'নগদ'),
    ('STRIPE',     'স্ট্রাইপ (কার্ড)'),
    # Customer pays via a static admin-uploaded personal QR (bKash/Nagad/
    # bank) outside the site and uploads a receipt — see ManualPaymentProof.
    # Order lands on payment_status=PENDING_VERIFICATION until admin review.
    ('MANUAL_QR',  'Bangla QR পেমেন্ট'),
    # Legacy value from before payment_method tracked the specific gateway
    # — kept only so existing historical orders still deserialize/display
    # correctly. Never written by new checkouts.
    ('ONLINE',     'অনলাইন পেমেন্ট'),
]

PAYMENT_STATUS_CHOICES = [
    ('UNPAID', 'অপরিশোধিত'),
    ('PAID',   'পরিশোধিত'),
    # Manual QR order created, receipt uploaded, awaiting admin review —
    # see ManualPaymentProof. Reverts to UNPAID if admin rejects the receipt.
    ('PENDING_VERIFICATION', 'যাচাই বাকি'),
    # Staff recorded some, but not all, of the money (e.g. a bKash advance
    # on a COD order) — see OrderPayment. Only ever set from the admin panel.
    ('PARTIAL', 'আংশিক পরিশোধিত'),
]

ORDER_SOURCE_CHOICES = [
    ('WEBSITE',    'ওয়েবসাইট'),
    ('MOBILE_APP', 'মোবাইল অ্যাপ'),
    ('AI_CHATBOT', 'ব্রাহ্মণ AI'),
    ('POS',        'POS'),
    # Placed by an external business through the partner API
    # (/api/partner/v1/) — see ApiPartner / ApiPartnerOrder.
    ('PARTNER',    'API পার্টনার'),
]

ALLOWED_TRANSITIONS = {
    'PENDING':    ['CONFIRMED', 'CANCELLED'],
    'CONFIRMED':  ['PACKED',    'CANCELLED'],
    'PACKED':     ['ASSIGNED',  'CANCELLED'],
    # PICKED is an optional waypoint, not a mandatory one — a courier that
    # reports a distinct pickup event (Pathao) passes through it, but
    # internal delivery (one admin action, no separate "picked up" click)
    # and couriers with no such granularity (Steadfast) still go straight
    # from ASSIGNED to ON_THE_WAY exactly as before.
    'ASSIGNED':   ['PICKED', 'RIDER_ASSIGNED', 'ON_THE_WAY', 'RETURNING', 'RETURNED'],
    'PICKED':     ['RIDER_ASSIGNED', 'ON_THE_WAY', 'RETURNING', 'RETURNED'],
    # A rider can be assigned either early (right after pickup, before
    # transit) or — as Pathao's real last-mile flow actually does — only
    # once the parcel is already ON_THE_WAY (main-haul transit finished,
    # a local rider now takes over for the final drop), so RIDER_ASSIGNED
    # has to be reachable from, and lead directly into delivery from,
    # either direction.
    'RIDER_ASSIGNED': ['ON_THE_WAY', 'DELIVERED', 'PARTIALLY_DELIVERED', 'RETURNING', 'RETURNED'],
    # PARTIALLY_DELIVERED covers two real cases: the courier reports it
    # directly while still ON_THE_WAY, or (more common in practice) an order
    # already marked DELIVERED turns out on reconciliation to have had some
    # items rejected/returned — partial_deliver() (order_service.py) handles
    # both, reversing the already-posted payment/cashback/referral journals
    # in the second case rather than assuming a clean slate.
    'ON_THE_WAY': ['RIDER_ASSIGNED', 'DELIVERED', 'PARTIALLY_DELIVERED', 'RETURNING', 'RETURNED'],
    # Returned before delivery: on its way back (RETURNING) or back with us
    # (RETURNED, via OrderService.receive_return). A courier can still
    # deliver a parcel it had started returning (customer called back).
    'RETURNING':  ['RETURNED', 'ON_THE_WAY', 'DELIVERED'],
    'DELIVERED':  ['RETURNED', 'PARTIALLY_DELIVERED', 'EXCHANGED'],
}


class SalesOrder(BaseModel):
    id                   = models.BigAutoField(primary_key=True)
    # Opaque public-facing identifier — exposed as `id` by SalesOrderSerializer
    # instead of the real bigint pk, so a tracking/pay-qr/order-detail link
    # can't be enumerated by guessing nearby sequential numbers. Named
    # legacy_uuid because it started as a backfill of the pre-migration PK
    # for old links; now every order (old and new) gets one via this default.
    legacy_uuid          = models.UUIDField(default=uuid4, unique=True, editable=False)
    order_number        = models.CharField(max_length=30, unique=True)
    customer            = models.ForeignKey(User, null=True, blank=True, on_delete=models.PROTECT, related_name='orders')
    # The staff member who rang up a POS sale — distinct from `customer`
    # (who the sale is FOR, if an existing customer was picked at the
    # register) and from `shipping_name` (who it ships TO). Null for every
    # self-checkout order (website/app/guest) — those aren't "created by"
    # staff at all, the customer's own shipping name already answers "who
    # placed this" for that case.
    created_by          = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='orders_created')
    is_guest            = models.BooleanField(default=False)
    guest_email         = models.EmailField(blank=True)
    status              = models.CharField(max_length=20, choices=ORDER_STATUS, default='PENDING')
    shipping_name_bn    = models.CharField(max_length=200)
    shipping_name_en    = models.CharField(max_length=200, blank=True)
    shipping_phone      = models.CharField(max_length=15)
    shipping_address_bn = models.TextField()
    shipping_address_en = models.TextField(blank=True)
    shipping_district   = models.CharField(max_length=100)
    shipping_thana      = models.CharField(max_length=100)
    shipping_post_code  = models.CharField(max_length=10)
    payment_method      = models.CharField(max_length=10, choices=PAYMENT_METHOD_CHOICES, default='COD')
    payment_status      = models.CharField(max_length=25, choices=PAYMENT_STATUS_CHOICES, default='UNPAID')
    # Sum of the OrderPayment rows staff recorded before delivery (advances).
    # Kept in step by OrderPaymentService; the courier collects only what's left.
    amount_paid         = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    subtotal            = models.DecimalField(max_digits=12, decimal_places=2)
    discount_amount     = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Portion of discount_amount that's a manually-applied staff/POS discount
    # (apply_discount / POS checkout's discount_type+value), as opposed to
    # each item's own product-level discount (already baked into its
    # unit_price). discount_amount itself is recomputed from current items
    # every time they change; this field is what lets that recomputation
    # still know how much staff discount to keep subtracting, since that
    # portion isn't stored on any item.
    staff_discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Auto-applied welcome discount on a registered customer's very first
    # order (SiteSetting.first_order_discount_percent) — tracked the same
    # way as staff_discount_amount, so a later item edit's recalculation
    # (_recalc_order_totals) keeps subtracting it correctly instead of
    # silently losing it.
    first_order_discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Discount from a PromoCode redeemed on this order (see
    # api.services.promo_service) — same field that used to hold the old
    # always-on mobile_app_order_discount_percent amount before that was
    # replaced by an explicit, trackable, time-limited code.
    mobile_app_discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # The actual code redeemed, if any — kept even though PromoCode rows can
    # be edited/retired later, so an order's history stays accurate.
    promo_code_used = models.CharField(max_length=32, blank=True, default='')
    tax_amount          = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    delivery_charge     = models.DecimalField(max_digits=8,  decimal_places=2, default=0)
    # Set by OrderService.waive_delivery_charge/restore_delivery_charge — a
    # deliberate staff decision that recalculate_delivery_charge (triggered
    # when assigning to a courier, which re-prices off the actual package
    # weight) must respect instead of silently overwriting delivery_charge
    # back to a nonzero rate.
    delivery_charge_waived = models.BooleanField(default=False)
    # Snapshot of the cart's total weight (sum of product.weight_kg * qty)
    # at checkout time, used to compute delivery_charge above via
    # DeliveryCharge.charge_for() — kept for the record so a delivery-charge
    # dispute can be traced back to what weight it was priced from.
    estimated_weight_kg = models.DecimalField(max_digits=8, decimal_places=3, null=True, blank=True)
    # The matching PaymentMethod row's charge_for(...) for whichever
    # gateway was actually used (e.g. code='SSLCOMMERZ') — already folded
    # into grand_total below; kept separately so the invoice and order
    # detail can show it as its own line item rather than an unexplained
    # gap between subtotal+delivery and grand_total.
    gateway_charge_amount = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    grand_total         = models.DecimalField(max_digits=12, decimal_places=2)
    # When staff last made a Bangla QR pay link for an order that wasn't placed
    # as MANUAL_QR (e.g. COD). Without it the public pay-qr page takes no
    # receipt, so nobody can put a stranger's COD order into review.
    qr_link_sent_at     = models.DateTimeField(null=True, blank=True)
    cashback_amount     = models.DecimalField(max_digits=8,  decimal_places=2, default=0)
    cashback_used       = models.DecimalField(max_digits=8,  decimal_places=2, default=0)
    notes_bn            = models.TextField(blank=True)
    notes_en            = models.TextField(blank=True)
    # Which channel placed this order — lets admin staff tell an AI-placed
    # order, a staff POS sale, and a normal website checkout apart at a
    # glance. WEBSITE covers both a real anonymous guest and a logged-in
    # customer's own self-checkout.
    source              = models.CharField(max_length=20, choices=ORDER_SOURCE_CHOICES, default='WEBSITE')
    # Which ad (if any) brought this website order — read from the link the
    # customer arrived on (utm_* / fbclid, see meta_events_service). Only our
    # own record: nothing here is sent to Meta.
    ad_source           = models.CharField(max_length=30, blank=True, default='')
    ad_campaign_id      = models.CharField(max_length=40, blank=True, default='', db_index=True)
    ad_id               = models.CharField(max_length=40, blank=True, default='')
    attribution         = models.JSONField(default=dict, blank=True)
    # Set only on a replacement order created by OrderService.create_exchange()
    # — lets both order detail pages render an "Exchanged ↔" cross-link
    # without a join through Exchange.
    exchanged_from      = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='exchange_replacements',
    )

    class Meta:
        ordering = ['-created_at']
        indexes = [
            # Matches Meta.ordering — the admin order list's default sort,
            # otherwise a full sequential scan + sort on every page load as
            # the table grows.
            models.Index(fields=['-created_at']),
            # The other columns the admin order list commonly filters by.
            models.Index(fields=['status']),
            models.Index(fields=['payment_status']),
            models.Index(fields=['shipping_phone']),
            models.Index(fields=['source']),
            # order_number/shipping_phone/shipping_name_bn are all searched
            # with icontains — a plain btree index (like shipping_phone's
            # above) can't accelerate that, needs pg_trgm + GIN.
            GinIndex(fields=['order_number'], name='order_number_trgm', opclasses=['gin_trgm_ops']),
            GinIndex(fields=['shipping_phone'], name='shipping_phone_trgm', opclasses=['gin_trgm_ops']),
            GinIndex(fields=['shipping_name_bn'], name='shipping_name_trgm', opclasses=['gin_trgm_ops']),
            # Admin's Cmd/Ctrl+K quick-search also OR's in shipping_address_bn.
            GinIndex(fields=['shipping_address_bn'], name='shipping_address_trgm', opclasses=['gin_trgm_ops']),
        ]

    def __str__(self):
        return self.order_number

    def can_transition_to(self, new_status: str) -> bool:
        return new_status in ALLOWED_TRANSITIONS.get(self.status, [])

    @property
    def amount_due(self):
        """What the customer still owes. 0 once PAID (the full amount is in)."""
        from decimal import Decimal
        if self.payment_status == 'PAID':
            return Decimal('0')
        return max(Decimal('0'), (self.grand_total or Decimal('0')) - (self.amount_paid or Decimal('0')))

    @property
    def cod_collect_amount(self):
        """What a courier should collect at the door: the whole total for an
        unpaid COD order, only the rest after a recorded advance, else nothing."""
        from decimal import Decimal
        if self.payment_method == 'COD' and self.payment_status in ('UNPAID', 'PARTIAL'):
            return self.amount_due
        return Decimal('0')


class OrderPayment(BaseModel):
    """Money staff recorded against an order before it was delivered — e.g. a
    ৳200 bKash advance on a COD order. Admin-only (customers can't pay part of
    an order on the website or app). Each one is booked as cash in and held as
    "Customer Advance" (2150) until delivery turns it into the sale; removing
    one before then reverses that booking (refund / mistake)."""
    METHOD_CHOICES = [
        ('BKASH', 'বিকাশ'),
        ('NAGAD', 'নগদ'),
        ('BANGLA_QR', 'বাংলা QR'),
        ('BANK', 'ব্যাংক ট্রান্সফার'),
    ]
    order       = models.ForeignKey(SalesOrder, on_delete=models.CASCADE, related_name='payments')
    amount      = models.DecimalField(max_digits=12, decimal_places=2)
    method      = models.CharField(max_length=10, choices=METHOD_CHOICES, default='BKASH')
    reference   = models.CharField(max_length=100, blank=True, default='')  # transaction ID
    note        = models.CharField(max_length=300, blank=True, default='')
    receipt     = models.ImageField(upload_to='order_payment_receipts/', null=True, blank=True)  # screenshot of the bKash/bank SMS
    received_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='order_payments')

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f'{self.order.order_number} ৳{self.amount} {self.method}'


class SalesOrderItem(models.Model):
    id              = models.BigAutoField(primary_key=True)
    legacy_uuid     = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    order           = models.ForeignKey(SalesOrder, on_delete=models.CASCADE, related_name='items')
    product         = models.ForeignKey(Product, on_delete=models.PROTECT)
    product_name_bn = models.CharField(max_length=300)
    product_name_en = models.CharField(max_length=300)
    original_unit_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    unit_price          = models.DecimalField(max_digits=12, decimal_places=2)
    quantity            = models.DecimalField(max_digits=10, decimal_places=3)
    line_total          = models.DecimalField(max_digits=12, decimal_places=2)
    # The specific variant ordered, snapshotted at checkout time — see
    # CartItem.variant for the full rationale. SET_NULL so a variant being
    # deleted later can't block deleting/editing it, or vanish the order
    # line; variant_label_bn/en below is what actually renders on
    # invoices/order history regardless.
    variant = models.ForeignKey(
        'ProductVariant', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
    )
    variant_label_bn = models.CharField(max_length=200, blank=True, default='')
    variant_label_en = models.CharField(max_length=200, blank=True, default='')


class Exchange(BaseModel):
    """Audit/link record for a customer exchange — NOT a parallel state
    machine. original_order transitions to EXCHANGED (see ALLOWED_TRANSITIONS)
    but new_order is a completely normal SalesOrder that goes through the
    usual PENDING→...→DELIVERED pipeline unmodified."""
    original_order = models.ForeignKey(SalesOrder, on_delete=models.PROTECT, related_name='exchanges')
    new_order      = models.OneToOneField(SalesOrder, on_delete=models.PROTECT, related_name='exchange_source')
    note_bn        = models.TextField(blank=True)
    note_en        = models.TextField(blank=True)
    delivery_charge_waived = models.BooleanField(default=False)
    # Snapshot of total returned-item value credited back (as store credit or
    # cash, depending on original_order.is_guest) — handy for admin display
    # without re-summing ExchangeItems every time.
    returned_value = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    created_by     = models.ForeignKey(User, on_delete=models.PROTECT, related_name='exchanges_created')

    class Meta:
        ordering = ['-created_at']


class ExchangeItem(models.Model):
    id            = models.BigAutoField(primary_key=True)
    legacy_uuid   = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    exchange      = models.ForeignKey(Exchange, on_delete=models.CASCADE, related_name='items')
    original_item = models.ForeignKey(SalesOrderItem, on_delete=models.PROTECT, related_name='exchange_items')
    quantity      = models.DecimalField(max_digits=10, decimal_places=3)
    # Snapshot at exchange time — same reasoning SalesOrderItem already
    # snapshots product_name_bn/en/unit_price instead of re-deriving from
    # Product later, so a subsequent price/cost change never rewrites history.
    unit_price    = models.DecimalField(max_digits=12, decimal_places=2)
    cost_price    = models.DecimalField(max_digits=12, decimal_places=2)


class OrderStatusLog(models.Model):
    id          = models.BigAutoField(primary_key=True)
    legacy_uuid = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    order       = models.ForeignKey(SalesOrder, on_delete=models.CASCADE, related_name='status_logs')
    from_status = models.CharField(max_length=20, blank=True)
    to_status   = models.CharField(max_length=20)
    changed_by  = models.ForeignKey(User, on_delete=models.PROTECT)
    changed_at  = models.DateTimeField(auto_now_add=True)
    note_bn     = models.TextField(blank=True)
    note_en     = models.TextField(blank=True)

    class Meta:
        ordering = ['changed_at']


class PaymentTransaction(models.Model):
    PAYMENT_TXN_STATUS = [
        ('INITIATED', 'শুরু হয়েছে'),
        ('PAID',      'পরিশোধিত'),
        ('FAILED',    'ব্যর্থ'),
        ('CANCELLED', 'বাতিল'),
    ]

    id           = models.BigAutoField(primary_key=True)
    legacy_uuid  = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    order        = models.OneToOneField(SalesOrder, on_delete=models.CASCADE, related_name='payment_transaction')
    tran_id      = models.CharField(max_length=100, unique=True)
    session_key  = models.CharField(max_length=200, blank=True)
    val_id       = models.CharField(max_length=200, blank=True)
    bank_tran_id = models.CharField(max_length=100, blank=True)
    card_type    = models.CharField(max_length=50, blank=True)
    amount       = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    status       = models.CharField(max_length=20, choices=PAYMENT_TXN_STATUS, default='INITIATED')
    created_at   = models.DateTimeField(auto_now_add=True)
    updated_at   = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.tran_id} — {self.status}'


class ManualPaymentProof(models.Model):
    """Receipt proof for a MANUAL_QR order — uploaded at checkout, reviewed
    by an admin via order_views.verify_manual_payment/reject_manual_payment.
    Unlike PaymentTransaction (a live gateway session), this never confirms
    itself; a human always makes the call."""
    STATUS_CHOICES = [
        ('PENDING',  'পর্যালোচনাধীন'),
        ('VERIFIED', 'যাচাইকৃত'),
        ('REJECTED', 'প্রত্যাখ্যাত'),
    ]

    id             = models.BigAutoField(primary_key=True)
    legacy_uuid    = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    order          = models.OneToOneField(SalesOrder, on_delete=models.CASCADE, related_name='manual_payment_proof')
    receipt_image  = models.ImageField(upload_to='manual_payment_receipts/')
    # The bKash/Nagad/bank number the customer paid FROM — optional, but
    # the single most useful cross-check field for an admin reviewing a
    # receipt screenshot against their own transaction history.
    sender_number  = models.CharField(max_length=20, blank=True)
    # The order's method before a receipt sent through a QR pay link turned it
    # into MANUAL_QR; put back if the receipt is rejected, so a COD order is
    # collected on delivery again. Blank = placed as MANUAL_QR.
    previous_payment_method = models.CharField(max_length=10, blank=True, default='')
    status         = models.CharField(max_length=10, choices=STATUS_CHOICES, default='PENDING')
    admin_note     = models.TextField(blank=True)
    reviewed_by    = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    reviewed_at    = models.DateTimeField(null=True, blank=True)
    created_at     = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'{self.order.order_number} — {self.status}'


class PendingCheckout(models.Model):
    """Tracks an online-payment checkout attempt from the moment SSLCommerz
    is initiated until payment is actually confirmed. The SalesOrder itself
    is only created once payment succeeds (see SSLCommerzService.
    confirm_payment) — not at checkout time — so a customer who opens the
    gateway page and backs out without paying leaves no abandoned PENDING/
    UNPAID order behind, and their cart is never touched. Everything here
    mirrors exactly what CheckoutService.checkout / GuestCheckoutService.
    checkout would otherwise put straight onto a SalesOrder; confirm_payment
    replays these fields to actually build one."""
    STATUS_CHOICES = [
        ('PENDING',   'অপেক্ষমান'),
        ('CONFIRMED', 'নিশ্চিত'),
        ('FAILED',    'ব্যর্থ'),
        ('CANCELLED', 'বাতিল'),
    ]
    id     = models.BigAutoField(primary_key=True)
    legacy_uuid = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    tran_id = models.CharField(max_length=100, unique=True)
    status  = models.CharField(max_length=20, choices=STATUS_CHOICES, default='PENDING')

    user        = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    is_guest    = models.BooleanField(default=False)
    guest_email = models.EmailField(blank=True)

    shipping_name_bn    = models.CharField(max_length=200)
    shipping_name_en    = models.CharField(max_length=200, blank=True)
    shipping_phone      = models.CharField(max_length=15)
    shipping_address_bn = models.TextField()
    shipping_address_en = models.TextField(blank=True)
    shipping_district   = models.CharField(max_length=100)
    shipping_thana      = models.CharField(max_length=100)
    shipping_post_code  = models.CharField(max_length=10)
    notes_bn            = models.TextField(blank=True)

    # [{product_id, product_name_bn, product_name_en, quantity, unit_price,
    #   original_unit_price, line_total}, ...] — quantity/prices as strings
    # (JSONField can't hold Decimal), parsed back to Decimal in confirm_payment.
    items_snapshot = models.JSONField(default=list)

    subtotal                    = models.DecimalField(max_digits=12, decimal_places=2)
    discount_amount             = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    first_order_discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    mobile_app_discount_amount  = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    promo_code_used             = models.CharField(max_length=32, blank=True, default='')
    delivery_charge             = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    estimated_weight_kg         = models.DecimalField(max_digits=8, decimal_places=3, null=True, blank=True)
    gateway_charge_amount       = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    grand_total                 = models.DecimalField(max_digits=12, decimal_places=2)
    # What the customer's cashback balance would cover at checkout time —
    # re-clamped against their live balance in confirm_payment, since it
    # could shift (another order, an admin adjustment) before payment
    # actually completes.
    cashback_used_estimate = models.DecimalField(max_digits=8, decimal_places=2, default=0)

    payment_method = models.CharField(max_length=20)
    source         = models.CharField(max_length=20, default='WEBSITE')

    created_order = models.OneToOneField(
        SalesOrder, null=True, blank=True, on_delete=models.SET_NULL, related_name='pending_checkout',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'PendingCheckout {self.tran_id} ({self.status})'


class DeliveryAssignment(BaseModel):
    order           = models.OneToOneField(SalesOrder, on_delete=models.CASCADE, related_name='delivery')
    delivery_person = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True,
        limit_choices_to={'role__code': 'DELIVERY'},
        related_name='deliveries',
    )
    assigned_at   = models.DateTimeField(auto_now_add=True)
    picked_up_at  = models.DateTimeField(null=True, blank=True)
    delivered_at  = models.DateTimeField(null=True, blank=True)
    tracking_note = models.TextField(blank=True)


# ─── Accounting ───────────────────────────────────────────────────────────────

ACCOUNT_TYPES = [
    ('ASSET',     'সম্পদ'),
    ('LIABILITY', 'দায়'),
    ('EQUITY',    'মূলধন'),
    ('REVENUE',   'আয়'),
    ('EXPENSE',   'খরচ'),
]


class Account(models.Model):
    id           = models.BigAutoField(primary_key=True)
    code         = models.CharField(max_length=10, unique=True)
    name_bn      = models.CharField(max_length=200)
    name_en      = models.CharField(max_length=200)
    account_type = models.CharField(max_length=20, choices=ACCOUNT_TYPES)
    parent       = models.ForeignKey('self', null=True, blank=True, on_delete=models.SET_NULL)
    is_active    = models.BooleanField(default=True)

    class Meta:
        ordering = ['code']

    def __str__(self):
        return f'{self.code} — {self.name_bn}'


class JournalEntry(models.Model):
    id             = models.BigAutoField(primary_key=True)
    legacy_uuid    = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    entry_number   = models.CharField(max_length=30, unique=True)
    reference_type = models.CharField(max_length=30, choices=[
        ('PURCHASE',         'ক্রয়'),
        ('SALE',             'বিক্রয়'),
        ('PAYMENT',          'পেমেন্ট'),
        ('RETURN',           'ফেরত'),
        ('ADJUSTMENT',       'সমন্বয়'),
        ('EXPENSE',          'খরচ'),
        ('EQUITY',           'ইক্যুইটি'),
        ('SUPPLIER_PAYMENT', 'সরবরাহকারী পেমেন্ট'),
        ('CAPITAL',          'মূলধন বিনিয়োগ'),
        ('LOAN_RECEIVED',    'ঋণ গ্রহণ'),
        ('LOAN_INTEREST',    'সুদ পরিশোধ'),
        ('LOAN_PRINCIPAL',   'ঋণ পরিশোধ'),
        ('PARTNER_COMMISSION', 'API পার্টনার কমিশন'),
        ('PARTNER_PAYOUT',     'API পার্টনার কমিশন পরিশোধ'),
        ('ORDER_ADVANCE',      'অর্ডার অগ্রিম'),
        ('PAID_RETURN',        'পেইড রিটার্ন'),
    ])
    # Generic reference to whatever this entry is about — order id, movement
    # id, payment id, etc. depending on reference_type. Not a real FK: the
    # referenced model varies and some of those PKs are UUID while others
    # (post UUID->bigint migration) are bigint, so this has to stay a string.
    reference_id   = models.CharField(max_length=40, null=True, blank=True)
    description_bn = models.TextField(blank=True)
    description_en = models.TextField(blank=True)
    created_by     = models.ForeignKey(User, on_delete=models.PROTECT)
    created_at     = models.DateTimeField(auto_now_add=True)
    is_posted      = models.BooleanField(default=False)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.entry_number


class JournalLine(models.Model):
    id            = models.BigAutoField(primary_key=True)
    legacy_uuid   = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    journal_entry = models.ForeignKey(JournalEntry, on_delete=models.CASCADE, related_name='lines')
    account       = models.ForeignKey(Account, on_delete=models.PROTECT)
    debit         = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    credit        = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    memo_bn       = models.TextField(blank=True)
    memo_en       = models.TextField(blank=True)


class Partner(BaseModel):
    name_bn           = models.CharField(max_length=200)
    name_en           = models.CharField(max_length=200, blank=True)
    equity_percentage = models.DecimalField(max_digits=5, decimal_places=2)
    invested_amount   = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    is_active         = models.BooleanField(default=True)

    class Meta:
        ordering = ['name_bn']

    def __str__(self):
        return f'{self.name_bn} ({self.equity_percentage}%)'


class PartnerProfitPayment(BaseModel):
    partner      = models.ForeignKey(Partner, on_delete=models.CASCADE, related_name='profit_payments')
    year         = models.IntegerField()
    month        = models.IntegerField()
    total_profit = models.DecimalField(max_digits=14, decimal_places=2)
    share_amount = models.DecimalField(max_digits=14, decimal_places=2)
    paid_amount  = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    paid_date    = models.DateField(null=True, blank=True)
    note         = models.TextField(blank=True)

    class Meta:
        ordering = ['-year', '-month', 'partner']
        unique_together = [['partner', 'year', 'month']]

    def __str__(self):
        return f'{self.partner.name_bn} — {self.year}/{self.month:02d}'


class LoanInvestor(BaseModel):
    name_bn       = models.CharField(max_length=200)
    name_en       = models.CharField(max_length=200, blank=True)
    phone         = models.CharField(max_length=20, blank=True)
    principal     = models.DecimalField(max_digits=14, decimal_places=2, help_text='Original loan amount')
    interest_rate = models.DecimalField(max_digits=5, decimal_places=2, help_text='Annual interest rate %')
    loan_date     = models.DateField()
    due_date      = models.DateField(null=True, blank=True)
    is_active     = models.BooleanField(default=True)
    note          = models.TextField(blank=True)

    class Meta:
        ordering = ['-loan_date']

    def __str__(self):
        return f'{self.name_bn} — ৳{self.principal} @ {self.interest_rate}%'


class LoanPayment(BaseModel):
    PAYMENT_TYPES = [
        ('INTEREST',  'সুদ পরিশোধ'),
        ('PRINCIPAL', 'আসল পরিশোধ'),
    ]
    loan         = models.ForeignKey(LoanInvestor, on_delete=models.PROTECT, related_name='payments')
    payment_type = models.CharField(max_length=10, choices=PAYMENT_TYPES)
    amount       = models.DecimalField(max_digits=12, decimal_places=2)
    paid_date    = models.DateField()
    note         = models.TextField(blank=True)
    created_by   = models.ForeignKey('User', on_delete=models.PROTECT, related_name='loan_payments')

    class Meta:
        ordering = ['-paid_date']

    def __str__(self):
        return f'{self.loan.name_bn} — {self.payment_type} ৳{self.amount}'


class Banner(BaseModel):
    title_bn    = models.CharField(max_length=200)
    title_en    = models.CharField(max_length=200)
    subtitle_bn = models.CharField(max_length=300, blank=True)
    subtitle_en = models.CharField(max_length=300, blank=True)
    badge_text  = models.CharField(max_length=50, blank=True)
    image       = models.ImageField(upload_to='banners/', blank=True, null=True)
    bg_color    = models.CharField(max_length=20, default='#FFF7ED')
    link        = models.CharField(max_length=300, blank=True)
    order       = models.PositiveIntegerField(default=0)
    is_active   = models.BooleanField(default=True)

    class Meta:
        ordering = ['order', 'created_at']

    def save(self, *args, **kwargs):
        if self.image and not getattr(self.image, '_committed', True):
            resize_image_field(self.image)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.title_en


class HeroSlide(BaseModel):
    title_bn      = models.CharField(max_length=200, blank=True)
    title_en      = models.CharField(max_length=200, blank=True)
    subtitle_bn   = models.CharField(max_length=300, blank=True)
    subtitle_en   = models.CharField(max_length=300, blank=True)
    cta_label_bn  = models.CharField(max_length=100, blank=True)
    cta_label_en  = models.CharField(max_length=100, blank=True)
    cta_link      = models.CharField(max_length=500, blank=True)
    image         = models.ImageField(upload_to='hero_slides/', blank=True, null=True)
    bg_color      = models.CharField(max_length=20, default='#FFF7ED', blank=True)
    order         = models.PositiveIntegerField(default=0)
    is_active     = models.BooleanField(default=True)

    class Meta:
        ordering = ['order', 'created_at']

    def save(self, *args, **kwargs):
        if self.image and not getattr(self.image, '_committed', True):
            # Full-width hero banners carry more visual detail than a
            # product thumbnail — 80KB's quality floor shows on an image
            # that large, so give it a bigger budget.
            resize_image_field(self.image, target_bytes=150 * 1024)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.title_en or self.title_bn or f'Slide {self.order}'


class PromoPopup(BaseModel):
    """A one-time announcement modal shown on the homepage — "one-time" is
    tracked entirely client-side (the frontend remembers a popup id has been
    seen in localStorage), nothing server-side. Supports several queued/
    scheduled campaigns at once (same list+order pattern as Banner/
    HeroSlide); which ONE actually shows is resolved by the public endpoint:
    is_active, within [valid_from, valid_until] if set, highest `order` first."""
    image       = models.ImageField(upload_to='promo_popups/')
    link        = models.CharField(max_length=300, blank=True)
    valid_from  = models.DateTimeField(null=True, blank=True)
    valid_until = models.DateTimeField(null=True, blank=True)
    order       = models.PositiveIntegerField(default=0)
    is_active   = models.BooleanField(default=True)

    class Meta:
        ordering = ['order', '-created_at']

    def save(self, *args, **kwargs):
        if self.image and not getattr(self.image, '_committed', True):
            resize_image_field(self.image, target_bytes=150 * 1024)
        super().save(*args, **kwargs)

    def __str__(self):
        return str(self.id)


# ─── Discounts ───────────────────────────────────────────────────────────────

class Discount(models.Model):
    TYPES = [('PERCENTAGE', 'শতাংশ (%)'), ('FLAT', 'নির্দিষ্ট পরিমাণ (৳)')]
    # Mirrors PromoCode.SCOPE_CHOICES — same exact-match-or-BOTH gating,
    # applied to an automatic product discount instead of a typed-in code.
    SCOPE_CHOICES = [
        ('MOBILE_APP', 'শুধু অ্যাপ'),
        ('WEBSITE',    'শুধু ওয়েবসাইট'),
        ('BOTH',       'অ্যাপ ও ওয়েবসাইট উভয়ই'),
    ]

    id             = models.BigAutoField(primary_key=True)
    product        = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='discounts')
    discount_type  = models.CharField(max_length=12, choices=TYPES)
    # Not required — a free_delivery-only promotion (no price cut at all)
    # leaves this at its default 0, which apply_discount treats as a no-op
    # on price.
    discount_value = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0'))
    scope          = models.CharField(max_length=20, choices=SCOPE_CHOICES, default='BOTH')
    # Not "whole order ships free" — this product's own weight is excluded
    # from the weight used to look up DeliveryCharge.charge_for() while
    # this discount is active, so other items in the same cart still get
    # charged for their own weight normally. Buying only free_delivery
    # items nets a 0kg chargeable weight, which is genuinely free. A
    # discount combining a price cut with free delivery just sets both
    # discount_value and this on the same row; a free-delivery-only
    # promotion sets discount_value=0. See Product.has_free_delivery and
    # CheckoutService/GuestCheckoutService's _chargeable_weight.
    free_delivery  = models.BooleanField(default=False)
    note           = models.CharField(max_length=200, blank=True)
    is_active      = models.BooleanField(default=True)
    start_date     = models.DateField(null=True, blank=True)
    end_date       = models.DateField(null=True, blank=True)
    created_at     = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.product.name_bn} — {self.discount_type} {self.discount_value}'


# ─── Delivery Charge Settings ─────────────────────────────────────────────────

class DeliveryCharge(models.Model):
    inside_dhaka  = models.DecimalField(max_digits=8, decimal_places=2, default=60)
    outside_dhaka = models.DecimalField(max_digits=8, decimal_places=2, default=120)
    # Optional weight-bracket tables, one per zone — each a list of
    # {"max_weight_kg": "...", "charge_amount": "..."} objects, sorted
    # ascending by max_weight_kg. When a weight is entered at delivery-
    # assignment time (see OrderService.recalculate_delivery_charge), the
    # charge for that zone becomes whichever bracket's max_weight_kg the
    # weight first fits under (the heaviest bracket also covers anything
    # above it). Empty list (the default) means no behavior change — the
    # flat zone rate above is used, exactly as today.
    inside_dhaka_weight_tiers  = models.JSONField(default=list, blank=True)
    outside_dhaka_weight_tiers = models.JSONField(default=list, blank=True)
    # Per-kg surcharge (rounded up to the next whole kg) applied on top of
    # the heaviest bracket's charge for weight beyond that bracket's
    # max_weight_kg — mirrors how couriers actually bill overweight parcels
    # ("15 BDT/kg after 2kg") instead of capping forever at the heaviest
    # bracket's flat rate. 0 (the default) keeps today's flat-cap behavior.
    inside_dhaka_extra_per_kg  = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    outside_dhaka_extra_per_kg = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    updated_at    = models.DateTimeField(auto_now=True)
    updated_by    = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)

    class Meta:
        verbose_name = 'Delivery Charge Settings'

    @classmethod
    def get(cls) -> 'DeliveryCharge':
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def charge_for(self, zone: str, weight=None) -> Decimal:
        base = self.inside_dhaka if zone == 'inside' else self.outside_dhaka
        if weight is None:
            return base
        tiers = self.inside_dhaka_weight_tiers if zone == 'inside' else self.outside_dhaka_weight_tiers
        if not tiers:
            return base
        sorted_tiers = sorted(tiers, key=lambda t: Decimal(str(t['max_weight_kg'])))
        w = Decimal(str(weight))
        for tier in sorted_tiers:
            if w <= Decimal(str(tier['max_weight_kg'])):
                return Decimal(str(tier['charge_amount']))
        heaviest = sorted_tiers[-1]
        extra_per_kg = self.inside_dhaka_extra_per_kg if zone == 'inside' else self.outside_dhaka_extra_per_kg
        overflow_kg = w - Decimal(str(heaviest['max_weight_kg']))
        extra_units = overflow_kg.to_integral_value(rounding=ROUND_CEILING) if overflow_kg > 0 else Decimal('0')
        return Decimal(str(heaviest['charge_amount'])) + extra_units * extra_per_kg

    def __str__(self):
        return f'ডেলিভারি চার্জ — ঢাকা: ৳{self.inside_dhaka}, বাইরে: ৳{self.outside_dhaka}'


class CashbackTier(models.Model):
    TYPES = [('FIXED', 'Fixed Amount'), ('PERCENTAGE', 'Percentage')]
    min_order_amount = models.DecimalField(max_digits=10, decimal_places=2)
    cashback_type    = models.CharField(max_length=10, choices=TYPES, default='FIXED')
    cashback_value   = models.DecimalField(max_digits=8, decimal_places=2)
    max_cashback     = models.DecimalField(max_digits=8, decimal_places=2, default=0)  # 0 = no cap
    is_active        = models.BooleanField(default=True)
    created_at       = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['min_order_amount']
        verbose_name = 'Cashback Tier'

    @classmethod
    def calculate(cls, order_amount: Decimal) -> Decimal:
        """Return cashback for the highest qualifying active tier."""
        tier = (
            cls.objects.filter(is_active=True, min_order_amount__lte=order_amount)
                       .order_by('-min_order_amount')
                       .first()
        )
        if not tier:
            return Decimal('0')
        if tier.cashback_type == 'FIXED':
            amount = tier.cashback_value
        else:
            amount = (order_amount * tier.cashback_value / 100).quantize(Decimal('0.01'))
        if tier.max_cashback > 0:
            amount = min(amount, tier.max_cashback)
        return amount

    def __str__(self):
        return f'৳{self.min_order_amount}+ → {self.cashback_type} {self.cashback_value}'


# ─── Notifications ────────────────────────────────────────────────────────────

class Notification(models.Model):
    id             = models.BigAutoField(primary_key=True)
    user           = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    title_bn       = models.CharField(max_length=200)
    title_en       = models.CharField(max_length=200)
    body_bn        = models.TextField(blank=True)
    body_en        = models.TextField(blank=True)
    is_read        = models.BooleanField(default=False)
    reference_type = models.CharField(max_length=30, blank=True)   # ORDER_CREATED, STATUS_CHANGED
    # Generic reference to whatever this notification is about — order id,
    # etc. Not a real FK: the referenced model varies and some of those PKs
    # are UUID while others (post UUID->bigint migration) are bigint, so
    # this has to stay a string.
    reference_id   = models.CharField(max_length=40, null=True, blank=True)
    created_at     = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.title_en} → {self.user.email}'


class DeviceToken(models.Model):
    """One row per device the mobile app has registered an FCM token for —
    see api/services/push_service.py, which is the only thing that reads
    this. Registered at app launch regardless of login state (`user` null
    means a guest install), so a promotional broadcast reaches every app
    install, not just logged-in accounts; `user` gets attached on login and
    detached (not deleted — the device keeps getting promo pushes) on
    logout, so per-user pushes (order status, etc) only ever go out while
    that account is actually the one signed in on that device. `token` is
    globally unique (not per-user) so re-registering the same device moves
    it to whichever account (or no account) is current."""
    id         = models.BigAutoField(primary_key=True)
    user       = models.ForeignKey(User, on_delete=models.CASCADE, related_name='device_tokens', null=True, blank=True)
    token      = models.CharField(max_length=255, unique=True)
    platform   = models.CharField(max_length=20, default='android')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'{self.platform} → {self.user.email if self.user else "guest"}'


class PromoPush(BaseModel):
    """Audit trail for an admin-triggered promotional broadcast — the
    Notification rows and the actual FCM sends themselves aren't linked
    back to this, it's purely a "what did we send and when" log for the
    admin panel's history list."""
    title_bn        = models.CharField(max_length=200)
    title_en        = models.CharField(max_length=200)
    body_bn         = models.TextField(blank=True)
    body_en         = models.TextField(blank=True)
    sent_by         = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='promo_pushes')
    # Optional per-campaign large image shown in the expanded push
    # notification — falls back to the fixed site logo (see
    # push_service._logo_image_url) when not provided. Standard FCM
    # recommendation: 2:1 ratio, 1024x512px, under 1MB.
    image           = models.ImageField(upload_to='promo_pushes/', blank=True, null=True)
    recipient_count = models.PositiveIntegerField(default=0)
    # How many of those actually got delivered per Firebase's own response —
    # separate from recipient_count (devices targeted) so a gap between the
    # two is visible at a glance: 0 delivered despite N targeted means
    # Firebase itself is rejecting every token (stale tokens, misconfigured
    # project, etc.), not an on-device display issue.
    delivered_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        if self.image and not getattr(self.image, '_committed', True):
            # 1024px cap (not the shared helper's 1600px default) to match
            # FCM's own recommended long side for a notification image —
            # a multi-MB upload here isn't just slow, it can make the
            # image silently fail to render in the push entirely (see
            # push_service._send_to_tokens and notification_service.dart's
            # foreground image fetch, both of which give up quietly on a
            # slow/failed download rather than erroring).
            resize_image_field(self.image, max_dimension=1024)
        super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.title_en} ({self.recipient_count} recipients)'


class SocialPost(BaseModel):
    """A Facebook Page / Instagram post (feed or story) made or scheduled
    from the admin panel's Marketing → Social Post page. Publishing is done
    by api.services.social_post_service — right away in a background thread,
    or by the per-minute heartbeat (api.health) once scheduled_at is due.

    `images` holds what to attach, in order:
      {"source": "product", "product_image_id": 12, "url": "https://..."}
      {"source": "upload",  "path": "social_posts/abc.jpg", "url": "https://..."}
      {"source": "facebook", "video": true}   a post made on Facebook itself (social_page_sync)
    An item with "video": true is a video; one with a path goes out instead of the photos.
    Uploaded files are only kept until the post is published, then deleted
    (path/url cleared) — nothing extra stays in storage.

    `results` is per platform:
      {"facebook":  {"status": "ok"|"failed"|"deleted", "ids": [...], "url": "...", "error": "..."},
       "instagram": {...}}
    """
    TYPE_FEED  = 'FEED'
    TYPE_STORY = 'STORY'
    TYPE_CHOICES = [(TYPE_FEED, 'Feed post'), (TYPE_STORY, 'Story')]

    # Written by the AI planner, waiting for someone to approve it. Never published.
    STATUS_DRAFT      = 'DRAFT'
    STATUS_SCHEDULED  = 'SCHEDULED'
    STATUS_PUBLISHING = 'PUBLISHING'
    STATUS_PUBLISHED  = 'PUBLISHED'
    STATUS_PARTIAL    = 'PARTIAL'
    STATUS_FAILED     = 'FAILED'
    STATUS_CANCELLED  = 'CANCELLED'
    # Every platform it went out on was deleted afterwards (shown in Trash).
    STATUS_DELETED    = 'DELETED'
    STATUS_CHOICES = [
        (STATUS_DRAFT,      'Draft'),
        (STATUS_SCHEDULED,  'Scheduled'),
        (STATUS_PUBLISHING, 'Publishing'),
        (STATUS_PUBLISHED,  'Published'),
        (STATUS_PARTIAL,    'Partially published'),
        (STATUS_FAILED,     'Failed'),
        (STATUS_CANCELLED,  'Cancelled'),
        (STATUS_DELETED,    'Deleted'),
    ]

    PLATFORM_FACEBOOK  = 'facebook'
    PLATFORM_INSTAGRAM = 'instagram'

    # Hashtags are typed inside the message itself.
    message      = models.TextField(blank=True)
    link         = models.URLField(max_length=500, blank=True)
    # Products the post was built from (the picker allows several).
    product_ids  = models.JSONField(default=list, blank=True)
    post_type    = models.CharField(max_length=8, choices=TYPE_CHOICES, default=TYPE_FEED)
    platforms    = models.JSONField(default=list)
    images       = models.JSONField(default=list, blank=True)
    # When to publish — set to "now" for an immediate post, so the same
    # due-post dispatcher handles both.
    scheduled_at = models.DateTimeField(db_index=True)
    is_scheduled = models.BooleanField(default=False)
    status       = models.CharField(max_length=12, choices=STATUS_CHOICES, default=STATUS_SCHEDULED, db_index=True)
    results      = models.JSONField(default=dict, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    posted_by    = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='social_posts')
    # Set only on AI-planned posts: the caption type and the admin's note it was written from.
    ai_type      = models.CharField(max_length=20, blank=True, default='')
    ai_note      = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.post_type} {self.status} {self.platforms}: {self.message[:40]}'


class SocialTemplate(BaseModel):
    """A reusable snippet for the Social Post form: a caption template or a
    set of hashtags, inserted with one click."""
    KIND_CAPTION  = 'CAPTION'
    KIND_HASHTAGS = 'HASHTAGS'
    KIND_CHOICES = [(KIND_CAPTION, 'Caption'), (KIND_HASHTAGS, 'Hashtag set')]

    name       = models.CharField(max_length=100)
    kind       = models.CharField(max_length=10, choices=KIND_CHOICES, default=KIND_CAPTION)
    text       = models.TextField()
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='social_templates')

    class Meta:
        ordering = ['kind', 'name']

    def __str__(self):
        return f'{self.kind}: {self.name}'


class SocialAutoReplyConfig(models.Model):
    """Admin control for automatic replies to Facebook comments (one row).
    The AI only decides what kind of comment it is; what gets posted is always
    one of the admin's own `templates` (see social_auto_reply_service)."""
    enabled         = models.BooleanField(default=False)
    # Comments older than this are never answered automatically.
    enabled_at      = models.DateTimeField(null=True, blank=True)
    delay_minutes   = models.PositiveSmallIntegerField(default=2)
    reply_questions = models.BooleanField(default=True)
    reply_location  = models.BooleanField(default=True)
    reply_praise    = models.BooleanField(default=True)
    reply_greetings = models.BooleanField(default=True)
    # {"question": ["..."], "praise": [...], ...}; a missing key uses the built-in wording.
    templates       = models.JSONField(default=dict, blank=True)
    # Claimed with a conditional UPDATE, so only one server process checks at a time.
    last_checked_at = models.DateTimeField(null=True, blank=True)
    last_error      = models.TextField(blank=True, default='')
    # Page webhook that tells us who commented (see social_names_service).
    webhook_verify_token = models.CharField(max_length=64, blank=True, default='')
    webhook_app_secret   = models.CharField(max_length=255, blank=True, default='')
    webhook_last_at      = models.DateTimeField(null=True, blank=True)
    webhook_last_named   = models.BooleanField(null=True, blank=True)

    @classmethod
    def get(cls):
        return cls.objects.get_or_create(pk=1)[0]


class SocialCommenter(models.Model):
    """Who wrote a Facebook comment, as told by the Page webhook: reading the
    comment itself leaves the name out for people without a role on our app."""
    comment_key = models.CharField(max_length=40, unique=True)  # last part of the comment id
    author_id   = models.CharField(max_length=64, blank=True)
    name        = models.CharField(max_length=200)
    created_at  = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class SocialAutoReply(BaseModel):
    """One Facebook comment the auto-reply has seen, and what came of it.
    comment_id is unique, which is what stops a second reply to a comment."""
    STATUS_WAITING = 'WAITING'
    STATUS_SENDING = 'SENDING'
    STATUS_REPLIED = 'REPLIED'
    STATUS_SKIPPED = 'SKIPPED'
    STATUS_FAILED  = 'FAILED'
    STATUS_CHOICES = [(s, s.title()) for s in (STATUS_WAITING, STATUS_SENDING, STATUS_REPLIED, STATUS_SKIPPED, STATUS_FAILED)]

    comment_id   = models.CharField(max_length=80, unique=True)
    post_id      = models.CharField(max_length=80, blank=True)
    author_id    = models.CharField(max_length=64, blank=True)
    author       = models.CharField(max_length=200, blank=True)
    text         = models.TextField(blank=True)
    url          = models.TextField(blank=True)
    kind         = models.CharField(max_length=12, blank=True)
    status       = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_WAITING)
    # Why it was skipped (a code the admin panel translates) or Meta's error.
    reason       = models.TextField(blank=True)
    reply        = models.TextField(blank=True)
    commented_at = models.DateTimeField()
    due_at       = models.DateTimeField()
    replied_at   = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-commented_at']
        indexes = [models.Index(fields=['status', 'due_at'], name='soc_autoreply_due_idx')]

    def __str__(self):
        return f'{self.status}: {self.text[:40]}'


class SocialImage(BaseModel):
    """A picture made by AI on Social Post → AI Media. Made in a background
    thread (api.services.social_image_service), so the page polls `status`.
    The picture itself never carries text: headline, price and logo are drawn
    over it in the browser, because image models misspell Bengali."""
    STATUS_GENERATING = 'GENERATING'
    STATUS_READY      = 'READY'
    STATUS_FAILED     = 'FAILED'
    STATUS_CHOICES = [(STATUS_GENERATING, 'Generating'), (STATUS_READY, 'Ready'), (STATUS_FAILED, 'Failed')]

    prompt        = models.TextField(blank=True)
    style         = models.CharField(max_length=20)
    ratio         = models.CharField(max_length=5, default='1:1')
    text_space    = models.BooleanField(default=True)
    # What the browser draws over the picture: the words with their size, colour and place
    # (clean_words in social_poster_service), or the older headline, sub, badge, position, logo, website.
    overlay       = models.JSONField(default=dict, blank=True)
    product       = models.ForeignKey(Product, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    product_image = models.ForeignKey(ProductImage, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    # ProductImage ids shown together with product_image in the same picture.
    extra_images  = models.JSONField(default=list, blank=True)
    image         = models.ImageField(upload_to='social_ai/', blank=True)
    status        = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_GENERATING)
    error         = models.CharField(max_length=300, blank=True, default='')
    created_by    = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.style} {self.status}: {self.prompt[:40]}'


class Review(BaseModel):
    product     = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='reviews')
    order       = models.ForeignKey(SalesOrder, on_delete=models.SET_NULL, null=True, related_name='reviews')
    user        = models.ForeignKey(User, on_delete=models.CASCADE, related_name='reviews')
    rating      = models.PositiveSmallIntegerField(choices=[(i, i) for i in range(1, 6)])
    comment     = models.TextField(blank=True)
    is_approved = models.BooleanField(default=False)

    class Meta:
        ordering = ['-created_at']
        unique_together = [('product', 'order', 'user')]
        # Backs the rating/review-count subquery run on every product-list
        # page load (ProductService._with_ratings).
        indexes = [models.Index(fields=['product', 'is_approved'])]

    def __str__(self):
        return f'{self.user.email} → {self.product.name_en} ({self.rating}★)'


# ─── Site Settings ─────────────────────────────────────────────────────────────

class SiteSetting(models.Model):
    PAGE_SIZE_CHOICES = [
        ('A4',      'A4 (210×297mm)'),
        ('A5',      'A5 (148×210mm)'),
        ('LETTER',  'US Letter (216×279mm)'),
        ('THERMAL', 'POS Thermal (80mm)'),
    ]
    # Invoice
    invoice_page_size = models.CharField(max_length=10, choices=PAGE_SIZE_CHOICES, default='A5')
    # General
    company_name_bn   = models.CharField(max_length=100, default='পূজারিঘর')
    company_name_en   = models.CharField(max_length=100, default='PujariGhar')
    contact_phone     = models.CharField(max_length=20, blank=True, default='01978604807')
    contact_email     = models.EmailField(blank=True, default='')
    address_bn        = models.TextField(blank=True, default='')
    address_en        = models.TextField(blank=True, default='')
    logo              = models.ImageField(upload_to='site/', null=True, blank=True)
    favicon           = models.ImageField(upload_to='site/', null=True, blank=True)
    # Mail / SMTP
    email_host        = models.CharField(max_length=255, blank=True, default='')
    email_port        = models.PositiveIntegerField(default=587)
    email_host_user   = models.CharField(max_length=255, blank=True, default='')
    email_host_password = models.CharField(max_length=255, blank=True, default='')
    email_use_tls     = models.BooleanField(default=True)
    email_default_from = models.EmailField(blank=True, default='')
    # Referral
    referral_bonus_amount = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('8.00'))
    # Auto-applied on a registered customer's very first order (self-checkout
    # only) — 0 disables it.
    first_order_discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('20.00'))
    # Delivery charge is waived when the order subtotal (after all other
    # discounts) is at or above this amount — applies uniformly to every
    # checkout channel (website, guest, mobile app; see CheckoutService.
    # checkout and GuestCheckoutService.checkout). 0 disables it.
    free_delivery_min_subtotal = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0'))
    # Telegram admin notifications
    telegram_bot_token = models.CharField(max_length=255, blank=True, default='')
    telegram_chat_id   = models.CharField(max_length=64, blank=True, default='')
    # Courier webhook events (Pathao/Steadfast) are far higher-volume than
    # the order-lifecycle events above (one order can fire 6-10+ of these),
    # so they go to a separate group chat rather than drowning out the main
    # one — same bot, just added to a second group. Blank disables this
    # channel without affecting telegram_chat_id's own notifications at all.
    telegram_courier_chat_id = models.CharField(max_length=64, blank=True, default='')
    # SMS customer notifications (BulkSMSBD)
    sms_api_key   = models.CharField(max_length=255, blank=True, default='')
    sms_sender_id = models.CharField(max_length=32, blank=True, default='')
    # AI product support chat (Gemini) — model name is admin-editable (not
    # hardcoded) since Google renames/retires free-tier model ids over time.
    gemini_api_key = models.CharField(max_length=255, blank=True, default='')
    # gemini-3.1-flash-lite — measured meaningfully faster/more reliable
    # than gemini-3.1-flash-lite for these quick lookup/tool-calling use cases
    # (support chat, insights, citations, address parsing), none of which
    # need the bigger model's extra reasoning. Still fully admin-editable
    # from Settings if a specific use case ever needs a different model.
    gemini_model   = models.CharField(max_length=64, blank=True, default='gemini-3.1-flash-lite')
    # Off by default — placing real orders (stock deduction, DB writes) is a
    # materially bigger risk than the read-only Q&A tools, so this needs an
    # explicit admin opt-in rather than working the moment a key is added.
    ai_ordering_enabled = models.BooleanField(default=False)
    # ব্রাহ্মণ AI on WhatsApp (Meta Cloud API) — same support_chat_service
    # logic as the website widget, reached via a WhatsApp Business number
    # instead. whatsapp_verify_token is invented by the admin (not issued by
    # Meta) and echoed back during the webhook verification handshake;
    # whatsapp_app_secret verifies the X-Hub-Signature-256 on every real
    # event, same role encrypted courier webhook secrets play elsewhere.
    whatsapp_phone_number_id = models.CharField(max_length=64, blank=True, default='')
    whatsapp_business_account_id = models.CharField(max_length=64, blank=True, default='')
    whatsapp_access_token = models.CharField(max_length=1024, blank=True, default='')
    whatsapp_app_secret = models.CharField(max_length=255, blank=True, default='')
    whatsapp_verify_token = models.CharField(max_length=255, blank=True, default='')
    whatsapp_enabled = models.BooleanField(default=False)
    # Lets the admin kill-switch either OAuth login/register button sitewide
    # (website + frontend) without touching the Facebook/Google app config —
    # e.g. while a provider's app review is pending or misbehaving.
    google_login_enabled = models.BooleanField(default=True)
    facebook_login_enabled = models.BooleanField(default=True)
    # Facebook Page posting from the admin panel (see facebook_page_service).
    # The token must be a *Page* access token (not a user token) carrying
    # pages_manage_posts + pages_read_engagement — one generated from a
    # long-lived user token doesn't expire unless the password changes or
    # the app is removed from the Page.
    facebook_page_id = models.CharField(max_length=64, blank=True, default='')
    facebook_page_access_token = models.CharField(max_length=1024, blank=True, default='')
    # Boosting Social Posts (Meta Marketing API): the ad account to spend
    # from, and a System User token with ads_management + ads_read that has
    # the ad account, Page and Instagram account assigned. A Page token
    # can't create ads.
    meta_ad_account_id = models.CharField(max_length=64, blank=True, default='')
    meta_ads_access_token = models.CharField(max_length=1024, blank=True, default='')
    # Website Meta Pixel / dataset (public — the browser loads it) and the
    # Conversions API token our server uses to send Purchase events for it.
    # test_event_code: while set, server events show under Events Manager →
    # Test events instead of counting as real ones.
    meta_pixel_id         = models.CharField(max_length=32, blank=True, default='')
    meta_capi_token       = models.CharField(max_length=1024, blank=True, default='')
    meta_test_event_code  = models.CharField(max_length=32, blank=True, default='')
    # Ad watch (ad_watch_service): Telegram alerts for running ads, and two
    # optional pause rules. Rules only ever pause — never spend more.
    ads_alerts_enabled       = models.BooleanField(default=True)
    ads_rule_max_cost        = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    ads_rule_max_cost_after  = models.DecimalField(max_digits=10, decimal_places=2, default=300)
    ads_rule_no_result_after = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # AI picture generation for Social Post → AI Media (see social_image_service).
    agnes_api_key = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        verbose_name = 'Site Setting'

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class PaymentMethod(models.Model):
    """One row per checkout payment option — a separate table (rather than
    booleans on SiteSetting) so new gateways can be added as data, not a
    schema change every time. `code` matches SalesOrder.PAYMENT_METHOD_CHOICES
    and is exactly what checkout requests send as payment_method — 'COD' or
    'SSLCOMMERZ' today, validated and charged via this row (see
    CheckoutService.checkout and GuestCheckoutService.checkout). BKASH/
    NAGAD/STRIPE rows exist purely so an admin can pre-configure them
    (enabled + charge %) before the gateway integration exists; toggling
    one on has no effect on checkout until that integration is actually
    built (it will branch on is_integrated / code the same way SSLCOMMERZ
    does now).
    """
    CHARGE_TYPE_CHOICES = [
        ('NONE',    'কোনো চার্জ নেই'),
        ('PERCENT', 'শতাংশ'),
        ('FLAT',    'নির্দিষ্ট পরিমাণ'),
    ]
    code          = models.CharField(max_length=20, unique=True)
    name_bn       = models.CharField(max_length=50)
    name_en       = models.CharField(max_length=50)
    logo          = models.ImageField(upload_to='payment_methods/', null=True, blank=True)
    is_enabled    = models.BooleanField(default=False)
    # Whether a real gateway service exists in code for this row yet —
    # never settable via the admin API's create/update endpoints, only by
    # a future code change wiring that gateway up (same as COD/SSLCOMMERZ
    # were). An admin-added row (e.g. a new mobile wallet) starts False —
    # it can be pre-configured (name, logo, charge) but not enabled — same
    # as the seeded BKASH/NAGAD/STRIPE placeholders.
    is_integrated = models.BooleanField(default=False)
    charge_type   = models.CharField(max_length=10, choices=CHARGE_TYPE_CHOICES, default='NONE')
    # Percent (e.g. 2.50 = 2.5%) when charge_type='PERCENT', a flat Taka
    # amount when charge_type='FLAT', ignored when charge_type='NONE'.
    charge_value  = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0'))
    sort_order    = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['sort_order']

    def __str__(self):
        return self.name_en

    def charge_for(self, amount: Decimal) -> Decimal:
        if self.charge_type == 'PERCENT':
            return (amount * self.charge_value / Decimal('100')).quantize(Decimal('0.01'))
        if self.charge_type == 'FLAT':
            return self.charge_value
        return Decimal('0')


class PromoCode(models.Model):
    """Replaces the old always-on, no-code mobile_app_order_discount_percent
    (SiteSetting) — that gave every app order a standing discount forever,
    with no way to track who actually used it or put a deadline on it. A
    promo code fixes both: the customer has to type it in, it's checked
    against a first-order-on-that-channel-only eligibility rule scoped to
    `scope` (see api.services.promo_service.validate_promo_code) and an optional date
    window, and every redemption bumps times_used so it's easy to see how
    many people actually used it. Kept as its own table (not a single
    settings field) so more codes can be added/retired over time without a
    schema change, mirroring PaymentMethod's own reasoning."""
    DISCOUNT_TYPE_CHOICES = [
        ('PERCENT', 'শতাংশ'),
        ('FLAT',    'নির্দিষ্ট পরিমাণ'),
    ]
    # MOBILE_APP/WEBSITE values match SalesOrder.source exactly (not a
    # separate vocabulary) so promo_service can compare scope == source
    # directly; BOTH is the one extra value it checks for explicitly.
    SCOPE_CHOICES = [
        ('MOBILE_APP', 'শুধু অ্যাপ'),
        ('WEBSITE',    'শুধু ওয়েবসাইট'),
        ('BOTH',       'অ্যাপ ও ওয়েবসাইট উভয়ই'),
    ]
    code           = models.CharField(max_length=32, unique=True)
    # Which channel this code can be redeemed from — checked against
    # SalesOrder.source (via the request's X-Client-Platform header, same
    # signal the order itself is tagged with), not User.registered_via, so
    # eligibility always reflects where THIS order is being placed.
    scope          = models.CharField(max_length=20, choices=SCOPE_CHOICES, default='MOBILE_APP')
    discount_type  = models.CharField(max_length=10, choices=DISCOUNT_TYPE_CHOICES, default='PERCENT')
    # Percent (e.g. 10.00 = 10%) when discount_type='PERCENT', a flat Taka
    # amount when discount_type='FLAT' — same charge_type/charge_value
    # split PaymentMethod already uses.
    discount_value = models.DecimalField(max_digits=8, decimal_places=2)
    # Both optional — leave blank for "starts immediately" / "no end date".
    valid_from  = models.DateTimeField(null=True, blank=True)
    valid_until = models.DateTimeField(null=True, blank=True)
    is_active   = models.BooleanField(default=True)
    times_used  = models.PositiveIntegerField(default=0)
    created_at  = models.DateTimeField(auto_now_add=True)
    updated_at  = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.code

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def is_valid_now(self) -> bool:
        if not self.is_active:
            return False
        now = timezone.now()
        if self.valid_from and now < self.valid_from:
            return False
        if self.valid_until and now > self.valid_until:
            return False
        return True

    def discount_for(self, subtotal: Decimal) -> Decimal:
        if self.discount_type == 'PERCENT':
            amount = (subtotal * self.discount_value / Decimal('100')).quantize(Decimal('0.01'))
        else:
            amount = self.discount_value
        return min(amount, subtotal)


class SmsLog(models.Model):
    STATUS_CHOICES = [
        ('SUCCESS', 'সফল'),
        ('FAILED',  'ব্যর্থ'),
    ]
    id            = models.BigAutoField(primary_key=True)
    order         = models.ForeignKey(SalesOrder, on_delete=models.SET_NULL, null=True, blank=True, related_name='sms_logs')
    phone         = models.CharField(max_length=20)
    message       = models.TextField()
    status        = models.CharField(max_length=10, choices=STATUS_CHOICES)
    response_code = models.CharField(max_length=10, blank=True, default='')
    response_text = models.CharField(max_length=255, blank=True, default='')
    # Billed SMS units for `message` (1 for a single segment, 2+ once it
    # splits) — computed once at send time so historical cost stays fixed
    # even if the segment-size heuristic changes later.
    segments      = models.PositiveSmallIntegerField(default=1)
    created_at    = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class WhatsAppConversation(models.Model):
    """One row per customer WhatsApp number — the server-side stand-in for
    what the website widget's browser normally holds (history, pending_order),
    since there's no frontend session on WhatsApp to carry that between
    messages. history mirrors support_chat_service.answer()'s expected shape
    exactly: [{'role': 'user'|'model', 'text': str}, ...]."""
    id                    = models.BigAutoField(primary_key=True)
    wa_id                 = models.CharField(max_length=32, unique=True)
    history               = models.JSONField(default=list, blank=True)
    pending_order         = models.JSONField(null=True, blank=True)
    # Guards against Meta's webhook retries (delivery isn't exactly-once)
    # reprocessing and double-replying to the same inbound message.
    last_message_id       = models.CharField(max_length=128, blank=True, default='')
    created_at            = models.DateTimeField(auto_now_add=True)
    updated_at            = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']


# ─── Referral ─────────────────────────────────────────────────────────────────

class ReferralBonus(models.Model):
    referrer      = models.ForeignKey(User, on_delete=models.CASCADE, related_name='referral_bonuses_earned')
    referred_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='referral_bonus_given')
    order         = models.ForeignKey('SalesOrder', on_delete=models.SET_NULL, null=True, related_name='referral_bonus')
    amount        = models.DecimalField(max_digits=8, decimal_places=2, default=8)
    created_at    = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('referrer', 'referred_user')]

    def __str__(self):
        return f'{self.referrer} ← {self.referred_user} ৳{self.amount}'


# ─── Marketing ─────────────────────────────────────────────────────────────────

class PromoEmail(BaseModel):
    TYPE_CHOICES = [
        ('NEW_PRODUCT', 'New Product'),
        ('NEW_PACKAGE', 'New Package'),
        ('OFFER',       'Offer'),
        ('GENERAL',     'General'),
    ]
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('SENT',    'Sent'),
        ('FAILED',  'Failed'),
    ]

    email_type      = models.CharField(max_length=20, choices=TYPE_CHOICES)
    subject_bn      = models.CharField(max_length=200)
    subject_en      = models.CharField(max_length=200)
    message_bn      = models.TextField()
    message_en      = models.TextField()
    status          = models.CharField(max_length=10, choices=STATUS_CHOICES, default='PENDING')
    recipient_count = models.PositiveIntegerField(default=0)
    sent_by         = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='promo_emails_sent')
    sent_at         = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.get_email_type_display()} — {self.subject_en}'


# ─── Personalization ────────────────────────────────────────────────────────
# Powers per-visitor product recommendations (home page / products page).
# `guest_id` is a frontend-issued cookie UUID, used when `user` is None so
# anonymous visitors still get personalized results.

class ProductView(models.Model):
    id         = models.BigAutoField(primary_key=True)
    user       = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='product_views')
    guest_id   = models.CharField(max_length=64, blank=True)
    product    = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='view_logs')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['user', 'created_at']),
            models.Index(fields=['guest_id', 'created_at']),
        ]


class SearchLog(models.Model):
    id         = models.BigAutoField(primary_key=True)
    user       = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='search_logs')
    guest_id   = models.CharField(max_length=64, blank=True)
    query      = models.CharField(max_length=200)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['user', 'created_at']),
            models.Index(fields=['guest_id', 'created_at']),
        ]


class BaynaBooking(BaseModel):
    """A বায়না (advance booking) request for a puja-related service — no
    payment is collected through the system; admin/staff follow up by phone
    to finalize price, assignment, and payment. `user`/`guest_id` mirror the
    dual-identity pattern used by ProductView/SearchLog above, so both
    logged-in customers and guests can submit a request."""

    SERVICE_TYPES = [
        ('PUJARI', 'পূজারী'),
        ('DHAKI', 'ঢাকি'),
        ('MURTI', 'মূর্তি'),
    ]
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('CONTACTED', 'Contacted'),
        ('CONFIRMED', 'Confirmed'),
        ('COMPLETED', 'Completed'),
        ('CANCELLED', 'Cancelled'),
    ]

    user         = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='bayna_bookings')
    guest_id     = models.CharField(max_length=64, blank=True, default='')
    service_type = models.CharField(max_length=10, choices=SERVICE_TYPES)
    event_date   = models.DateField()
    name         = models.CharField(max_length=150)
    phone        = models.CharField(max_length=20)
    email        = models.EmailField(blank=True, default='')
    location     = models.CharField(max_length=300)
    description  = models.TextField()
    status       = models.CharField(max_length=12, choices=STATUS_CHOICES, default='PENDING')
    admin_notes  = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.get_service_type_display()} — {self.name} ({self.event_date})'


# ─── Google Analytics / Search Console Integration ────────────────────────────
# Singleton row holding the OAuth connection used to pull GA4 + Search Console
# data into the admin dashboard. Tokens are stored encrypted (see api/utils/crypto.py)
# since a leaked refresh token grants standing read access to the connected Google account.

class GoogleIntegration(models.Model):
    is_connected           = models.BooleanField(default=False)
    connected_by           = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    connected_at           = models.DateTimeField(null=True, blank=True)
    refresh_token_encrypted = models.TextField(blank=True, default='')
    access_token           = models.TextField(blank=True, default='')
    token_expiry           = models.DateTimeField(null=True, blank=True)
    scopes                 = models.TextField(blank=True, default='')
    ga4_property_id        = models.CharField(max_length=64, blank=True, default='')
    ga4_property_name      = models.CharField(max_length=255, blank=True, default='')
    gsc_site_url           = models.CharField(max_length=500, blank=True, default='')
    # Google Play Console (Analytics -> App tab): which app, and the bucket
    # Play drops its daily install/rating CSV reports into
    # (Play Console -> Download reports -> "Cloud Storage URI").
    play_package_name      = models.CharField(max_length=255, blank=True, default='')
    play_bucket            = models.CharField(max_length=255, blank=True, default='')
    updated_at             = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Google Integration'

    @classmethod
    def get(cls) -> 'GoogleIntegration':
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return f'Google Integration — {"connected" if self.is_connected else "not connected"}'


# ─── Courier integrations ──────────────────────────────────────────────────────
# Multi-provider by design: each row is one configured courier (Steadfast today,
# Pathao/RedX later) — adding a provider is a new row + a new service class
# (see api/services/courier/), not a schema change. Keys are stored encrypted
# the same way GoogleIntegration's refresh token is (see api/utils/crypto.py).

class CourierProvider(models.Model):
    code                     = models.CharField(max_length=20, unique=True)
    name                     = models.CharField(max_length=100)
    base_url                 = models.CharField(max_length=255)
    api_key_encrypted        = models.TextField(blank=True, default='')
    secret_key_encrypted     = models.TextField(blank=True, default='')
    webhook_secret_encrypted = models.TextField(blank=True, default='')
    # Pathao's webhook setup has its own one-time verification challenge,
    # separate from webhook_secret_encrypted above (which WE generate and
    # give to the courier, checked via X-PATHAO-Signature on every real
    # event) — this one Pathao generates and shows on ITS dashboard when the
    # webhook URL is registered; our endpoint has to echo it straight back
    # as a response header to prove we control the URL. Not encrypted: its
    # confidentiality protects nothing (it's an echo-back token, not a
    # credential that grants access), unlike the other secret fields here.
    webhook_verification_secret = models.CharField(max_length=100, blank=True, default='')
    is_active                = models.BooleanField(default=False)
    # OAuth providers (e.g. Pathao) — api_key/secret_key above double as
    # client_id/client_secret for these; username/password are the merchant
    # login used for the password grant, store_id is the Pathao merchant
    # store to ship from, and the token fields cache the issued OAuth token
    # so every request doesn't re-authenticate (refreshed on expiry by the
    # provider's service class, which persists the new token back here).
    username_encrypted       = models.TextField(blank=True, default='')
    password_encrypted       = models.TextField(blank=True, default='')
    # Carrybee's third static credential (alongside api_key/secret_key
    # doubling as its Client-ID/Client-Secret headers) — sent as
    # Client-Context on every request. Unused by every other provider.
    client_context_encrypted = models.TextField(blank=True, default='')
    store_id                 = models.CharField(max_length=50, blank=True, default='')
    access_token_encrypted   = models.TextField(blank=True, default='')
    refresh_token_encrypted  = models.TextField(blank=True, default='')
    token_expires_at         = models.DateTimeField(null=True, blank=True)
    # Some couriers (e.g. Pathao) deduct a cash-handling/collection fee —
    # a percentage of the COD amount actually collected — before remitting
    # the rest, on top of the delivery_charge already accounted for
    # separately. 0 by default (no behavior change for a provider that
    # doesn't charge one, or until an admin configures the real rate here).
    cod_fee_percent          = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    # Shown publicly at checkout as a "delivery partner" — active providers
    # only, see courier_views.delivery_partners.
    logo                     = models.ImageField(upload_to='couriers/', null=True, blank=True)
    created_at               = models.DateTimeField(auto_now_add=True)
    updated_at               = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name


class CourierConsignment(BaseModel):
    id               = models.BigAutoField(primary_key=True)
    legacy_uuid      = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    order            = models.OneToOneField(SalesOrder, on_delete=models.CASCADE, related_name='courier_consignment')
    provider         = models.ForeignKey(CourierProvider, on_delete=models.PROTECT, related_name='consignments')
    consignment_id   = models.CharField(max_length=50, blank=True, default='')
    tracking_code    = models.CharField(max_length=50, blank=True, default='')
    status           = models.CharField(max_length=50, blank=True, default='')
    cod_amount       = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    delivery_charge  = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    weight           = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    tracking_message = models.TextField(blank=True, default='')
    raw_response     = models.JSONField(default=dict, blank=True)
    created_by       = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    # The order's amount to collect changed after booking (items edited, an
    # advance recorded …) and no courier API can change a booked parcel: the
    # new amount waits here until staff set it in the courier's own merchant
    # panel and tick it done (see courier_cod_service).
    cod_update_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    cod_update_since  = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f'{self.provider.code} — {self.tracking_code or self.consignment_id}'


class CourierTrackingEvent(models.Model):
    SOURCE_CHOICES = [('WEBHOOK', 'Webhook'), ('POLL', 'Poll')]

    id           = models.BigAutoField(primary_key=True)
    consignment  = models.ForeignKey(CourierConsignment, on_delete=models.CASCADE, related_name='events')
    status       = models.CharField(max_length=50, blank=True, default='')
    message      = models.TextField(blank=True, default='')
    source       = models.CharField(max_length=10, choices=SOURCE_CHOICES)
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class CourierReturnRequest(BaseModel):
    STATUS_CHOICES = [
        ('pending', 'Pending'), ('approved', 'Approved'), ('processing', 'Processing'),
        ('completed', 'Completed'), ('cancelled', 'Cancelled'),
    ]

    consignment         = models.ForeignKey(CourierConsignment, on_delete=models.CASCADE, related_name='return_requests')
    provider_request_id = models.CharField(max_length=50, blank=True, default='')
    reason               = models.TextField(blank=True, default='')
    status               = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    created_by           = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)


# ─── Short Links ──────────────────────────────────────────────────────────────
# Self-hosted URL shortener — used to fit long links (e.g. a UUID-keyed order
# tracking URL) into SMS without eating extra segments, without depending on
# a third-party shortening service.

def _gen_short_code():
    chars = string.ascii_letters + string.digits
    while True:
        code = ''.join(secrets.choice(chars) for _ in range(7))
        if not ShortLink.objects.filter(code=code).exists():
            return code


class ShortLink(models.Model):
    code       = models.CharField(max_length=12, unique=True, default=_gen_short_code, editable=False)
    target_url = models.URLField(max_length=500)
    created_at = models.DateTimeField(auto_now_add=True)
    hits       = models.PositiveIntegerField(default=0)


# ─── Blog ───────────────────────────────────────────────────────────────────────
# Content-marketing pages (festival guides, buying guides, FAQs) — the guide's
# "biggest opportunity" since this kind of content ranks easier than product pages.

class BlogPost(BaseModel):
    title_bn = models.CharField(max_length=300)
    title_en = models.CharField(max_length=300)
    slug     = models.SlugField(max_length=320, unique=True, null=True, blank=True)

    # SEO
    seo_title_bn        = models.CharField(max_length=70, blank=True, default='')
    seo_title_en         = models.CharField(max_length=70, blank=True, default='')
    meta_description_bn = models.CharField(max_length=170, blank=True, default='')
    meta_description_en  = models.CharField(max_length=170, blank=True, default='')
    focus_keyword        = models.CharField(max_length=150, blank=True, default='')
    canonical_url        = models.URLField(max_length=500, blank=True, default='')

    # Content — stores Tiptap's HTML output
    body_bn      = models.TextField(blank=True, default='')
    body_en      = models.TextField(blank=True, default='')
    cover_image  = models.ImageField(upload_to='blog/', null=True, blank=True)

    is_active     = models.BooleanField(default=True)
    published_at  = models.DateTimeField(null=True, blank=True)
    created_by    = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ['-published_at', '-created_at']

    def __str__(self):
        return self.title_bn or self.title_en

    def save(self, *args, **kwargs):
        if not self.slug:
            from django.utils.text import slugify
            base = slugify(self.title_en) or slugify(self.title_bn, allow_unicode=True) or 'post'
            slug = base
            n = 1
            while BlogPost.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                n += 1
                slug = f'{base}-{n}'
            self.slug = slug
        super().save(*args, **kwargs)


class BlogAiJob(BaseModel):
    """One AI writing run for the blog (api/services/blog_ai_service.py):
    topic -> keyword research -> draft -> review -> final (BN + EN) -> SEO
    fields + GEO score -> cover image, saved as an unpublished BlogPost.
    A COVER job only (re)makes the cover of an existing post. Runs in a
    background thread; the admin page polls this row for progress."""
    KIND_POST  = 'POST'
    KIND_COVER = 'COVER'
    KIND_CHOICES = [(KIND_POST, 'Full post'), (KIND_COVER, 'Cover only')]

    STATUS_RUNNING = 'RUNNING'
    STATUS_DONE    = 'DONE'
    STATUS_FAILED  = 'FAILED'
    STATUS_CHOICES = [(STATUS_RUNNING, 'Running'), (STATUS_DONE, 'Done'), (STATUS_FAILED, 'Failed')]

    kind    = models.CharField(max_length=10, choices=KIND_CHOICES, default=KIND_POST)
    topic   = models.CharField(max_length=300, blank=True, default='')
    notes   = models.TextField(blank=True, default='')
    status  = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_RUNNING)
    # Current step code (KEYWORDS, DRAFT, REVIEW, FINAL, ENGLISH, SEO, SAVING, COVER).
    step    = models.CharField(max_length=20, blank=True, default='')
    # Live note under the current step, e.g. "retrying in 20 seconds".
    detail  = models.CharField(max_length=300, blank=True, default='')
    error   = models.TextField(blank=True, default='')
    # The cover failing doesn't fail the post — the reason is kept here.
    cover_error = models.CharField(max_length=300, blank=True, default='')

    keywords      = models.JSONField(default=dict, blank=True)
    review_notes  = models.JSONField(default=list, blank=True)
    geo_score     = models.PositiveSmallIntegerField(null=True, blank=True)
    geo_breakdown = models.JSONField(default=list, blank=True)
    word_count_bn = models.PositiveIntegerField(default=0)
    word_count_en = models.PositiveIntegerField(default=0)
    cover_size_kb = models.PositiveIntegerField(null=True, blank=True)
    # Every finished cover drawn in this run (storage paths, best first by
    # Gemini's pick) — the admin can switch the post to another one.
    cover_options = models.JSONField(default=list, blank=True)
    cover_choice  = models.PositiveSmallIntegerField(default=0)

    post       = models.ForeignKey(BlogPost, null=True, blank=True, on_delete=models.SET_NULL, related_name='ai_jobs')
    # Optional: the post is about this product — the AI gets its full details
    # and the cover is built from its real photo.
    product    = models.ForeignKey('Product', null=True, blank=True, on_delete=models.SET_NULL, related_name='blog_ai_jobs')
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ['-created_at']


# ─── Partner API ──────────────────────────────────────────────────────────────

class ApiPartner(BaseModel):
    """An external business allowed to use the partner API (/api/partner/v1/):
    browse the catalog and place / list / cancel its own orders.

    Unrelated to `Partner` above (profit-share investors).

    Two separate credentials:
      * client_id + client_secret — for their SERVER. Exchanged at
        /api/partner/v1/auth/token/ for a short-lived Bearer access token
        (OAuth2 client-credentials style). Only the secret's SHA-256 hash is
        stored; it is shown once when created/rotated. `secret_version` is
        baked into every issued token, so rotating the secret instantly
        invalidates all tokens issued before.
      * contact_email + portal password — for a PERSON to sign in to the
        docs portal (/api/partner/v1/docs/). Standard Django password hash."""
    name           = models.CharField(max_length=200)
    contact_name   = models.CharField(max_length=200, blank=True, default='')
    contact_phone  = models.CharField(max_length=20, blank=True, default='')
    contact_email  = models.EmailField(unique=True)
    client_id      = models.CharField(max_length=40, unique=True, db_index=True)
    client_secret_hash = models.CharField(max_length=64)
    secret_version = models.PositiveIntegerField(default=1)
    portal_password = models.CharField(max_length=128, blank=True, default='')
    is_active      = models.BooleanField(default=True)
    can_order      = models.BooleanField(default=True)
    rate_limit_per_minute = models.PositiveIntegerField(default=60)
    # % of each DELIVERED order's product subtotal (excl. delivery charge)
    # the partner earns. Snapshotted onto ApiPartnerOrder at order time, so
    # changing it later never re-prices orders already placed.
    commission_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    notes          = models.TextField(blank=True, default='')
    last_used_at   = models.DateTimeField(null=True, blank=True)
    created_by     = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name

    # Lets an ApiPartner stand in as DRF's request.user.
    @property
    def is_authenticated(self) -> bool:
        return True

    def set_portal_password(self, raw: str) -> None:
        from django.contrib.auth.hashers import make_password
        self.portal_password = make_password(raw)

    def check_portal_password(self, raw: str) -> bool:
        from django.contrib.auth.hashers import check_password
        return bool(self.portal_password) and check_password(raw, self.portal_password)


class ApiPartnerOrder(BaseModel):
    """Links a SalesOrder to the ApiPartner that placed it. `partner_reference`
    is the partner's own order id — unique per partner, so a retried create
    request returns the existing order instead of placing a duplicate."""
    partner           = models.ForeignKey(ApiPartner, on_delete=models.PROTECT, related_name='orders')
    order             = models.OneToOneField(SalesOrder, on_delete=models.CASCADE, related_name='partner_link')
    partner_reference = models.CharField(max_length=100, null=True, blank=True)
    # Commission — see api/partner_api/commission.py. commission_percent is
    # the partner's rate when the order was placed; commission_amount is what
    # is currently BOOKED (journaled) as earned: 0 until delivered, back to 0
    # if returned/cancelled.
    commission_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    commission_amount  = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    commission_earned_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['partner', 'partner_reference'],
                name='uniq_partner_reference_per_partner',
            ),
        ]

    def __str__(self):
        return f'{self.partner.name} → {self.order.order_number}'


class ApiPartnerPayout(BaseModel):
    """Commission paid out to an API partner. Posting it settles the
    Partner Commission Payable account (Dr 2270 / Cr cash or bank)."""
    METHOD_CHOICES = [
        ('CASH', 'নগদ'), ('BANK', 'ব্যাংক'), ('BKASH', 'বিকাশ'), ('NAGAD', 'নগদ (মোবাইল)'), ('OTHER', 'অন্যান্য'),
    ]
    partner    = models.ForeignKey(ApiPartner, on_delete=models.PROTECT, related_name='payouts')
    amount     = models.DecimalField(max_digits=12, decimal_places=2)
    paid_on    = models.DateField()
    method     = models.CharField(max_length=10, choices=METHOD_CHOICES, default='CASH')
    reference  = models.CharField(max_length=100, blank=True, default='')
    note       = models.TextField(blank=True, default='')
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        ordering = ['-paid_on', '-created_at']

    def __str__(self):
        return f'{self.partner.name} — ৳{self.amount} ({self.paid_on})'


# ─── Service health (API home page status graph) ─────────────────────────────

class ApiHealthMinute(models.Model):
    """One row per minute the API process was alive (written by the
    heartbeat thread in api/health.py) plus that minute's request counters.
    A missing minute = the server was down. Pruned after 90 days."""
    minute      = models.DateTimeField(unique=True)  # UTC, truncated to the minute
    requests    = models.PositiveIntegerField(default=0)
    errors_4xx  = models.PositiveIntegerField(default=0)
    errors_5xx  = models.PositiveIntegerField(default=0)
    total_ms    = models.BigIntegerField(default=0)

    class Meta:
        ordering = ['-minute']


# ─── Ad tools: watch log, festival planner, A/B tests ────────────────────────

class AdWatchEvent(BaseModel):
    """One alert or rule action by ad_watch_service. `key` makes each one
    happen once (e.g. "<ad>:rejected", or "<ad>:spike:<date>" once a day)."""
    key         = models.CharField(max_length=160, unique=True)
    ad_id       = models.CharField(max_length=40, blank=True, default='', db_index=True)
    campaign_id = models.CharField(max_length=40, blank=True, default='')
    kind        = models.CharField(max_length=30)
    message     = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-created_at']


class AdFestival(BaseModel):
    """A festival the admin plans boosts around. Dates are entered by hand —
    lunar-calendar festivals move every year."""
    name_bn = models.CharField(max_length=120)
    name_en = models.CharField(max_length=120, blank=True, default='')
    date    = models.DateField(db_index=True)
    note    = models.CharField(max_length=300, blank=True, default='')
    # Which festival this is (DURGA, KALI, …) — the Market Demand analyzer
    # matches it to keywords' festival_kinds for the season score. Blank = other.
    kind    = models.CharField(max_length=20, blank=True, default='', db_index=True)
    # Worked out by api/services/hindu_calendar.py (not typed in). Editing the
    # date makes it a manual row; deleting an auto row only hides it, so the
    # yearly fill doesn't bring it back.
    is_auto      = models.BooleanField(default=False)
    is_dismissed = models.BooleanField(default=False, db_index=True)

    class Meta:
        ordering = ['date']


class ScheduledBoost(BaseModel):
    """A boost the heartbeat starts by itself at start_at (festival planner).
    The post may still be waiting to be published at planning time."""
    STATUS_PENDING, STATUS_DONE, STATUS_FAILED, STATUS_CANCELLED = 'PENDING', 'DONE', 'FAILED', 'CANCELLED'
    STATUS_CHOICES = [(x, x) for x in (STATUS_PENDING, STATUS_DONE, STATUS_FAILED, STATUS_CANCELLED)]

    festival    = models.ForeignKey(AdFestival, on_delete=models.SET_NULL, null=True, blank=True, related_name='boosts')
    post        = models.ForeignKey(SocialPost, on_delete=models.CASCADE, related_name='scheduled_boosts')
    platform    = models.CharField(max_length=20)
    payload     = models.JSONField(default=dict)   # the boost screen's choices (ad_boost_runner.clean)
    start_at    = models.DateTimeField(db_index=True)
    status      = models.CharField(max_length=12, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    campaign_id = models.CharField(max_length=40, blank=True, default='')
    error       = models.TextField(blank=True, default='')
    created_by  = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        ordering = ['start_at']


class AdAbTest(BaseModel):
    """Two boosts started together with the budget split, differing only in
    audience or in post; the comparison is read live from Meta."""
    KIND_AUDIENCE, KIND_POST = 'AUDIENCE', 'POST'
    STATUS_RUNNING, STATUS_STOPPED = 'RUNNING', 'STOPPED'

    name       = models.CharField(max_length=120)
    kind       = models.CharField(max_length=10, choices=[(KIND_AUDIENCE, 'Audience'), (KIND_POST, 'Post')])
    goal       = models.CharField(max_length=20)
    # [{"label": "A", "post_id": "...", "platform": "facebook", "targeting": {...}, "campaign_id": "..."}, …]
    variants   = models.JSONField(default=list)
    budget     = models.DecimalField(max_digits=10, decimal_places=2)   # per variant, as chosen (daily or total)
    budget_type = models.CharField(max_length=10)
    days       = models.PositiveSmallIntegerField()
    ends_at    = models.DateTimeField()
    status     = models.CharField(max_length=10, default=STATUS_RUNNING)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        ordering = ['-created_at']


class AdAudiencePreset(BaseModel):
    """A saved audience choice (locations, age, gender, interests, Meta
    audiences) to reuse in any boost — ours only, nothing on Meta."""
    name      = models.CharField(max_length=80, unique=True)
    targeting = models.JSONField(default=dict)

    class Meta:
        ordering = ['name']


class AdAdvice(BaseModel):
    """One run of the ad advisor (Ads Center → AI পরামর্শ): the numbers it
    looked at, the ready-to-start suggestions (each with the exact payload
    the one-click button runs) and the AI's written analysis."""
    data        = models.JSONField(default=dict)
    suggestions = models.JSONField(default=list)
    analysis    = models.JSONField(default=list)   # AI bullet points
    ai_error    = models.CharField(max_length=500, blank=True, default='')
    created_by  = models.ForeignKey('User', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        ordering = ['-created_at']



# ─── Market Demand analyzer (admin research, Bangladesh-wide) ────────────────

class MarketKeyword(BaseModel):
    """One Hindu religious product the Market Demand analyzer checks across
    Bangladesh (api/services/market_demand_service.py). The raw signals from
    each source are stored here; the scores are worked out when read, so a
    change to the offline mark or the festival dates shows at once."""
    OFFLINE_CHOICES = [('', 'Not marked'), ('EASY', 'Easy to find'), ('RARE', 'Rare'), ('NONE', 'Not available')]

    name_bn   = models.CharField(max_length=150)
    name_en   = models.CharField(max_length=150, blank=True, default='')
    category  = models.CharField(max_length=30, default='OTHER', db_index=True)
    # What is searched — blank falls back to the name.
    search_bn = models.CharField(max_length=150, blank=True, default='')
    search_en = models.CharField(max_length=150, blank=True, default='')
    festival_kinds = models.JSONField(default=list, blank=True)   # ["DURGA", "KALI"]
    offline_availability = models.CharField(max_length=4, choices=OFFLINE_CHOICES, blank=True, default='')
    is_active = models.BooleanField(default=True)
    # Where it came from: GOOGLE (found in real Google/YouTube searches by the
    # discovery step), PLANNER (Keyword Planner file), STARTER (first seed
    # list) or MANUAL (typed in on the Keyword List page).
    SOURCE_CHOICES = [('AI', 'AI top-100 list'), ('GOOGLE', 'Google searches'), ('PLANNER', 'Keyword Planner'),
                      ('STARTER', 'Starter list'), ('MANUAL', 'Added by hand')]
    source    = models.CharField(max_length=10, choices=SOURCE_CHOICES, default='MANUAL', db_index=True)
    # Discovery evidence: {"hits": 7, "buy_intent": true, "trends_top": 85,
    # "rising": "+250%", "examples": ["শাঁখা পলা দাম", …], "seen_at": "…"}
    discovery = models.JSONField(default=dict, blank=True)

    # Google Trends (Bangladesh, last 12 months), relative to the anchor term.
    trends_ratio    = models.FloatField(null=True, blank=True)
    trends_months   = models.JSONField(default=list, blank=True)   # [{"month": "2026-01", "value": 12.5}, …]
    trends_regions  = models.JSONField(default=list, blank=True)   # [{"name": "Dhaka Division", "value": 100}, …]
    trends_at       = models.DateTimeField(null=True, blank=True)
    # Google + YouTube autocomplete suggestions.
    related_queries = models.JSONField(default=list, blank=True)
    suggest_at      = models.DateTimeField(null=True, blank=True)
    # Google Ads Keyword Planner export, uploaded by the admin.
    planner_label   = models.CharField(max_length=40, blank=True, default='')
    planner_min     = models.PositiveIntegerField(null=True, blank=True)
    planner_max     = models.PositiveIntegerField(null=True, blank=True)
    planner_at      = models.DateTimeField(null=True, blank=True)
    # Daraz search (online supply).
    daraz_listings  = models.PositiveIntegerField(null=True, blank=True)   # estimated matching listings
    daraz_checked   = models.PositiveSmallIntegerField(null=True, blank=True)  # first-page items looked at
    daraz_matched   = models.PositiveSmallIntegerField(null=True, blank=True)  # of those, matching ones
    daraz_sellers   = models.PositiveSmallIntegerField(null=True, blank=True)
    daraz_in_stock  = models.PositiveSmallIntegerField(null=True, blank=True)
    daraz_reviews   = models.PositiveIntegerField(null=True, blank=True)
    daraz_price_min = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    daraz_price_max = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    daraz_top       = models.JSONField(default=list, blank=True)   # [{"name", "price", "reviews", "seller", "url"}]
    daraz_at        = models.DateTimeField(null=True, blank=True)
    # Last failure per source, e.g. {"trends": "Google blocked the request"}.
    source_errors   = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['category', 'name_bn']

    def __str__(self):
        return self.name_bn


class MarketDemandRun(BaseModel):
    """One background analysis run over all active keywords."""
    STATUS_RUNNING, STATUS_DONE, STATUS_FAILED = 'RUNNING', 'DONE', 'FAILED'
    STATUS_CHOICES = [(x, x) for x in (STATUS_RUNNING, STATUS_DONE, STATUS_FAILED)]

    status      = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_RUNNING)
    step        = models.CharField(max_length=20, blank=True, default='')   # TRENDS, SUGGEST, DARAZ
    done        = models.PositiveIntegerField(default=0)
    total       = models.PositiveIntegerField(default=0)
    detail      = models.CharField(max_length=300, blank=True, default='')
    error       = models.TextField(blank=True, default='')
    warnings    = models.JSONField(default=list, blank=True)
    is_auto     = models.BooleanField(default=False)
    finished_at = models.DateTimeField(null=True, blank=True)
    started_by  = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        ordering = ['-created_at']
