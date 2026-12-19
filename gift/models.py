import logging

from django.contrib.auth.models import AbstractUser
from django.core.validators import FileExtensionValidator
from django.db import models
from django.utils import timezone

from .decor import LIST_EMOJI_CHOICES
from .exchange_kinds import DEFAULT_KIND, ICON_CHOICES, KIND_CHOICES, kind_for
from .themes import DEFAULT_THEME, THEME_CHOICES

logger = logging.getLogger(__name__)


def _random_jpeg_name(folder):
    """An upload path that says nothing about who it is. Media URLs on S3 are
    public and unsigned, so the name is all that keeps a photo of a child from
    being guessed."""
    import uuid

    return f'{folder}/{uuid.uuid4().hex}.jpg'


# Module-level functions (not lambdas), so migrations can name them
def profile_picture_path(instance, filename):
    return _random_jpeg_name('profile_pictures')


def profile_picture_web_path(instance, filename):
    return _random_jpeg_name('profile_pictures/web')


def profile_picture_thumbnail_path(instance, filename):
    return _random_jpeg_name('profile_pictures/thumbnails')


def wishlist_image_path(instance, filename):
    return _random_jpeg_name('wishlist_images')


def _random_name_keeping_extension(folder, filename):
    """For uploads stored as sent (not re-encoded to JPEG). Random like the
    rest, because S3 storage overwrites a name that's already taken."""
    import os
    import uuid

    return f'{folder}/{uuid.uuid4().hex}{os.path.splitext(filename)[1].lower()}'


def family_image_path(instance, filename):
    return _random_name_keeping_extension('family_images', filename)


def suggestion_image_path(instance, filename):
    return _random_name_keeping_extension('suggestions', filename)


class WikiUser(AbstractUser):
    family_name = models.ForeignKey(
        'Family', on_delete=models.SET_NULL, null=True, blank=True, related_name='WikiUsers'
    )
    birthday = models.DateField(
        null=True, blank=True, help_text="User's birthday for organizing wishlists by season."
    )
    profile_picture = models.ImageField(
        upload_to=profile_picture_path,
        blank=True,
        null=True,
        help_text='Profile picture (will be automatically resized)',
    )
    profile_picture_thumbnail = models.ImageField(
        upload_to=profile_picture_thumbnail_path,
        blank=True,
        null=True,
        help_text='Thumbnail version (160x160)',
    )
    secret_santa_target = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='secret_santa_of',
        help_text="The person this user drew for the Christmas exchange."
    )
    profile_picture_web = models.ImageField(
        upload_to=profile_picture_web_path, blank=True, null=True, help_text='Web version (400x400)'
    )

    @property
    def is_kid(self):
        from datetime import date
        if not self.birthday:
            return False
        today = date.today()
        age = today.year - self.birthday.year - ((today.month, today.day) < (self.birthday.month, self.birthday.day))
        return age < 18

    scraped_page_selected = models.BooleanField(
        default=False, help_text='Whether user has selected a scraped wiki page to import'
    )
    selected_scraped_page = models.ForeignKey(
        'ScrapedWikiPage',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='selected_by_users',
        help_text='The scraped wiki page this user selected to import',
    )
    # Picked on My Lists; see gift/themes.py. Only the brand colour changes.
    color_palette = models.CharField(
        max_length=20,
        choices=THEME_CHOICES,
        default=DEFAULT_THEME,
        help_text='Colour theme for the interface',
    )
    # The list My Lists opens with, expanded at the top — and the one quick
    # add's "Mine" goes to when you have several.
    pinned_wishlist = models.ForeignKey(
        'WishList',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
        help_text='The list pinned to the top of My Lists',
    )

    def __str__(self):
        return self.username

    def get_profile_picture_url(self):
        """The profile picture's URL, or None if there isn't one.

        No existence check: on S3 that would be a request per avatar per page.
        `cleanup_missing_profile_pictures` clears references to lost files.
        """
        return self.profile_picture.url if self.profile_picture else None

    def get_profile_picture_web_url(self):
        """The web-sized profile picture's URL, or None if there isn't one."""
        return self.profile_picture_web.url if self.profile_picture_web else None

    def get_avatar_url(self):
        """The small square picture avatars show, or None for initials."""
        if self.profile_picture_thumbnail:
            return self.profile_picture_thumbnail.url
        return self.get_profile_picture_web_url()

    @property
    def initials(self):
        if self.first_name:
            return f'{self.first_name[:1]}{self.last_name[:1]}'.upper()
        return self.username[:2].upper()

    PICTURE_FIELDS = ('profile_picture', 'profile_picture_web', 'profile_picture_thumbnail')

    def _stored_picture_names(self):
        return [getattr(self, name).name for name in self.PICTURE_FIELDS if getattr(self, name)]

    def remove_profile_picture(self):
        """Back to initials, and the files go too."""
        names = self._stored_picture_names()
        for name in self.PICTURE_FIELDS:
            setattr(self, name, None)
        self.save(update_fields=list(self.PICTURE_FIELDS))
        from .utils import delete_stored_files

        delete_stored_files(self._meta.get_field('profile_picture').storage, names)

    def save(self, *args, **kwargs):
        # A new upload (from the profile page or admin) is replaced by clean,
        # square copies before anything is stored: the raw photo would keep
        # its GPS position at a public URL. `_committed` is False only for a
        # file that hasn't reached storage yet; don't test `hasattr(field,
        # 'read')`, which opens the stored file on every save.
        #
        # `_profile_picture_box` is the frame the person chose, set by
        # ProfilePictureForm for this one save. It is always taken off here:
        # a stale one must never crop a later photo. Without it (admin, a
        # script) the picture is the centre square.
        box = self.__dict__.pop('_profile_picture_box', None)
        old_names = []
        if self.profile_picture and not self.profile_picture._committed:
            from .utils import process_profile_picture

            try:
                original, web, thumbnail = process_profile_picture(self.profile_picture, box)
            except ValueError:
                # Forms reject these before getting here; never store one raw
                logger.warning('Unreadable profile picture dropped', extra={'user_id': self.pk})
                self.profile_picture = None
            else:
                if self.pk:
                    previous = WikiUser.objects.filter(pk=self.pk).first()
                    old_names = previous._stored_picture_names() if previous else []
                self.profile_picture = original
                self.profile_picture_web = web
                self.profile_picture_thumbnail = thumbnail

        super().save(*args, **kwargs)

        if old_names:
            from .utils import delete_stored_files

            delete_stored_files(self._meta.get_field('profile_picture').storage, old_names)


class Family(models.Model):
    name = models.CharField(max_length=255, default='My Family')
    description = models.TextField(blank=True, null=True)
    image = models.ImageField(
        upload_to=family_image_path,
        blank=True,
        null=True,
        validators=[FileExtensionValidator(allowed_extensions=['jpg', 'jpeg', 'png'])],
    )

    def __str__(self):
        return self.name


class WishList(models.Model):
    owner = models.ForeignKey(WikiUser, on_delete=models.CASCADE, related_name='owned_wishlist')
    dependent = models.ForeignKey(
        WikiUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='stewarded_wishlists',
    )
    managers = models.ManyToManyField(
        WikiUser,
        related_name='managed_wishlists',
        blank=True,
        help_text='Additional users who can manage this list',
    )
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    # Cover photo, from 🎨 Decorate. Always stored as a cleaned JPEG
    # (utils.process_cover_image), so any photo a phone hands over is fine.
    image = models.ImageField(upload_to=wishlist_image_path, blank=True, null=True)
    emoji = models.CharField(max_length=8, choices=LIST_EMOJI_CHOICES, blank=True, default='')
    # A theme key (gift/themes.py); blank means each visitor's own colour
    accent = models.CharField(max_length=20, choices=THEME_CHOICES, blank=True, default='')
    family_category = models.CharField(max_length=255, default='General')  # Default value
    family_name = models.ForeignKey(
        Family, on_delete=models.SET_NULL, null=True, blank=True, related_name='wishlists'
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.title


class Item(models.Model):
    """
    Item model = an item represents an individual item on a WishList. An Item can have multiple Variations, Suggestions,


    Attributes:
        wishlist (ForeignKey): The WishList the Item belongs to
        name (CharField): The name of the Item
        description (TextField): The description of the Item
        purchased (BooleanField): The status of the Item
        considered_by (ManyToManyField): Givers thinking of buying it — as secret as purchased
        is_priority (BooleanField): Whether the owner marked this as a most-wanted item
        is_sneaky (BooleanField): Whether this is a sneaky item hidden from the list owner
        added_by (ForeignKey): Who first added the item; never overwritten on edit
        archived_at (DateTimeField): When the owner moved this received gift to the archive
        thank_you_sent (BooleanField): Whether the owner sent a thank-you for this gift
        price (DecimalField): The price of the Item
        price_range (CharField): A price range category for the item
        created_at (DateTimeField): The date and time the Item was created
        updated_at (DateTimeField): The date and time the Item was last updated
    """

    PRICE_RANGE_CHOICES = [
        ('under_50', 'Under $50'),
        ('under_100', 'Under $100'),
        ('under_200', 'Under $200'),
        ('under_500', 'Under $500'),
        ('over_expectations', 'Over Expectations 😄'),
    ]

    wishlist = models.ForeignKey(WishList, on_delete=models.CASCADE, related_name='items')
    name = models.CharField(max_length=255)  # Required field - no default
    description = models.TextField(blank=True)
    purchased = models.BooleanField(default=False)
    is_priority = models.BooleanField(
        default=False, help_text='Mark as one of your most-wanted items'
    )
    is_sneaky = models.BooleanField(
        default=False,
        help_text='Surprise item added by someone else — hidden from the list owner',
    )
    archived_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='When the owner moved this received gift to their archive',
    )
    thank_you_sent = models.BooleanField(
        default=False, help_text='Whether the owner sent a thank-you for this gift'
    )
    price = models.DecimalField(max_digits=10, decimal_places=2, blank=True, null=True)
    price_range = models.CharField(
        max_length=20,
        choices=PRICE_RANGE_CHOICES,
        blank=True,
        null=True,
        help_text='Select a price range category',
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    purchased_by = models.ForeignKey(
        WikiUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='purchased_items'
    )
    updated_by = models.ForeignKey(
        WikiUser, on_delete=models.CASCADE, related_name='updated_%(class)s_records', null=True
    )
    considered_by = models.ManyToManyField(
        WikiUser,
        blank=True,
        related_name='considered_items',
        help_text=(
            'Givers thinking of buying this. Kept as secret as purchased: only '
            'people who may see purchases (access.sees_purchases) ever learn it.'
        ),
    )
    added_by = models.ForeignKey(
        WikiUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='added_items',
        help_text=(
            'Who first added this item. Set once and never overwritten, unlike '
            'updated_by — attribution on a sneaky item is what stops two people '
            'buying the same idea.'
        ),
    )
    url = models.URLField(blank=True, null=True, help_text='Link to the product page')
    is_deleted = models.BooleanField(default=False)

    def save(self, *args, **kwargs):
        if 'current_user' in kwargs:
            current_user = kwargs.pop('current_user')
            self.updated_by = current_user
            # added_by is set once, on creation only. updated_by is overwritten
            # by every subsequent edit, which makes it useless for attribution.
            if self._state.adding and self.added_by_id is None:
                self.added_by = current_user
        if self.pk:
            try:
                previous = Item.objects.get(pk=self.pk)
                if not previous.is_deleted and self.is_deleted:
                    logger.info(
                        'Item soft-deleted',
                        extra={'item_id': self.pk, 'wishlist_id': self.wishlist_id},
                    )
                if previous.purchased != self.purchased:
                    if self.purchased:
                        logger.info(
                            'Item purchased',
                            extra={
                                'item_id': self.pk,
                                'wishlist_id': self.wishlist_id,
                                'purchased_by': getattr(self.purchased_by, 'email', None),
                            },
                        )
                    else:
                        logger.info(
                            'Item unpurchased',
                            extra={'item_id': self.pk, 'wishlist_id': self.wishlist_id},
                        )
            except Item.DoesNotExist:
                pass
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class Suggestion(models.Model):
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name='suggestions')
    name = models.CharField(max_length=255, default='My Suggestion')
    hyperlink = models.URLField(blank=True, null=True)  # Allow null and blank
    description = models.TextField(blank=True, null=True)
    image = models.ImageField(upload_to=suggestion_image_path, blank=True, null=True)  # Image field
    suggested_price = models.DecimalField(
        max_digits=10, decimal_places=2, blank=True, null=True
    )  # Optional price field
    suggested_by = models.ForeignKey(
        WikiUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='suggested_items'
    )  # Track who suggested it
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    is_deleted = models.BooleanField(default=False)  # Soft deletion

    def __str__(self):
        return self.name


class ItemGroup(models.Model):
    wishlist = models.ForeignKey(WishList, on_delete=models.CASCADE, related_name='groups')
    name = models.CharField(max_length=255, default='My Group')
    description = models.TextField(blank=True, null=True)
    items = models.ManyToManyField(Item, related_name='groups')

    def __str__(self):
        return self.name


class Category(models.Model):
    family = models.ForeignKey(
        Family, on_delete=models.CASCADE, related_name='categories', null=True, blank=True
    )
    name = models.CharField(max_length=255, default='My Category')
    description = models.TextField(blank=True, null=True)
    items = models.ManyToManyField(Item, related_name='categories')

    class Meta:
        verbose_name_plural = 'Categories'
        unique_together = ['family', 'name']  # Category names must be unique within a family

    def __str__(self):
        return self.name


class FeatureFlag(models.Model):
    """
    Manage feature flags from the admin interface.
    Changes take effect without server restart when cache is cleared.

    Admin can enable/disable features in real-time from /admin/.
    """

    name = models.CharField(
        max_length=100, unique=True, help_text='Flag name (e.g., STEWARD_PROXY_ENABLED)'
    )
    enabled = models.BooleanField(default=False, help_text='Whether this feature is enabled')
    description = models.TextField(blank=True, help_text='What this feature does')
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'feature_flags'
        ordering = ['name']
        verbose_name = 'Feature Flag'
        verbose_name_plural = 'Feature Flags'

    def __str__(self):
        status = '✅ Enabled' if self.enabled else '❌ Disabled'
        return f'{self.name} - {status}'


class ScrapedWikiPage(models.Model):
    """
    Stores scraped gift list pages from the old PBworks wiki.
    Users can select a scraped page to import their items.
    """

    title = models.CharField(max_length=255)
    url = models.URLField(help_text='Original URL from the wiki')
    scraped_at = models.DateTimeField(help_text='When this page was scraped')
    item_count = models.IntegerField(default=0, help_text='Number of items on this page')
    is_imported = models.BooleanField(
        default=False, help_text='Whether items have been imported by a user'
    )
    imported_by = models.ForeignKey(
        WikiUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='imported_scraped_pages',
        help_text='User who imported this page',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['title']
        verbose_name = 'Scraped Wiki Page'
        verbose_name_plural = 'Scraped Wiki Pages'

    def __str__(self):
        return f'{self.title} ({self.item_count} items)'


class ScrapedWikiItem(models.Model):
    """
    Stores individual items from scraped wiki pages.
    """

    scraped_page = models.ForeignKey(
        ScrapedWikiPage, on_delete=models.CASCADE, related_name='items'
    )
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, help_text='Item description')
    purchased = models.BooleanField(
        default=False, help_text='Whether item was marked as purchased in original wiki'
    )
    original_text = models.TextField(blank=True, help_text='Original text as scraped from wiki')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Scraped Wiki Item'
        verbose_name_plural = 'Scraped Wiki Items'

    def __str__(self):
        return f'{self.name} ({self.scraped_page.title})'


class AllowedEmail(models.Model):
    """
    Emails allowed to log into the application.
    Replaces the environment variable allowlist.
    """

    email = models.EmailField(unique=True, help_text='Email address allowed to log in')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['email']
        verbose_name = 'Allowed Email'
        verbose_name_plural = 'Allowed Emails'

    def __str__(self):
        return self.email


class LinkedEmail(models.Model):
    """
    Additional emails linked to a specific user account.
    If a user logs in with this email, they will be authenticated as the linked user.
    """

    user = models.ForeignKey(WikiUser, on_delete=models.CASCADE, related_name='linked_emails')
    email = models.EmailField(unique=True, help_text='Secondary email address')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['email']
        verbose_name = 'Linked Email'
        verbose_name_plural = 'Linked Emails'

    def __str__(self):
        return f"{self.email} -> {self.user.username}"

class Season(models.Model):
    name = models.CharField(max_length=50, unique=True, help_text="e.g., 'Summer'")
    start_month = models.IntegerField(help_text="Numeric month (1-12)")
    end_month = models.IntegerField(help_text="Numeric month (1-12)")

    def __str__(self):
        return self.name


class ChangelogEntry(models.Model):
    """
    A "What's new" announcement. Unseen active entries are shown on the home
    page until the user dismisses them or opens the What's New page (either
    adds them to seen_by).
    """

    slug = models.SlugField(unique=True)
    title = models.CharField(max_length=120)
    body = models.TextField(help_text='Plain text, one or two friendly sentences')
    published_at = models.DateField()
    is_active = models.BooleanField(default=True)
    seen_by = models.ManyToManyField(
        WikiUser,
        blank=True,
        related_name='seen_changelog_entries',
        help_text='Users who have dismissed this entry',
    )

    class Meta:
        ordering = ['-published_at', '-id']
        verbose_name = 'Changelog Entry'
        verbose_name_plural = 'Changelog Entries'

    def __str__(self):
        return self.title


class Exchange(models.Model):
    """
    A gift exchange: people opt in, the organizer draws names, and each person
    privately learns who they're giving to. The family names it — "Secret
    Santa" is only the default. Logic lives in gift/exchange.py.

    Its curators — the organizer who made it, plus anyone they name — run it:
    they draw names, say who to keep apart (ExchangeKeepApart) and can open
    the draw to adjust it by hand. Nobody else sees a pairing but its giver;
    see ExchangeParticipant.
    """

    name = models.CharField(max_length=80, default='Secret Santa')
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default=DEFAULT_KIND)
    icon = models.CharField(max_length=8, choices=ICON_CHOICES, blank=True, default='')
    organizer = models.ForeignKey(
        WikiUser, on_delete=models.SET_NULL, null=True, related_name='organized_exchanges'
    )
    # Co-curators; the organizer is always one and isn't listed here.
    curators = models.ManyToManyField(WikiUser, blank=True, related_name='curated_exchanges')
    budget = models.CharField(max_length=40, blank=True, help_text='e.g. "$50"')
    exchange_date = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)
    drawn_at = models.DateTimeField(null=True, blank=True)
    # Letters stay with their writers until the organizer hands them out;
    # one written after that is delivered as soon as it's saved.
    letters_delivered_at = models.DateTimeField(null=True, blank=True)
    # After delivery, a page of every letter both sides agreed to share
    board_enabled = models.BooleanField(default=False)
    # Wrapped-up exchanges leave the home page but keep their history.
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return self.name

    @property
    def is_drawn(self):
        return self.drawn_at is not None

    @property
    def days_until(self):
        """Days until the exchange date: 0 on the day, None without a date or after."""
        if not self.exchange_date:
            return None
        days = (self.exchange_date - timezone.localdate()).days
        return days if days >= 0 else None

    @property
    def letters_delivered(self):
        return self.letters_delivered_at is not None

    @property
    def is_over(self):
        """The exchange has happened: letters handed out, or its date gone by.
        Once a giver has looked at it after that, it leaves their home page
        (ExchangeParticipant.finished_seen_at) — still active, just not pinned."""
        if self.letters_delivered:
            return True
        return bool(self.exchange_date and self.exchange_date < timezone.localdate())

    @property
    def kind_info(self):
        return kind_for(self.kind)

    @property
    def display_icon(self):
        return self.icon or self.kind_info.icon


class ExchangeParticipant(models.Model):
    """
    Someone opted into an exchange, and — once names are drawn — who they give
    to. The receiver is secret: keep it out of __str__, admin, logs and flash
    messages. It's shown to the giver, and to the exchange's curators on the
    one page made for adjusting the draw — nowhere else.
    """

    exchange = models.ForeignKey(Exchange, on_delete=models.CASCADE, related_name='participants')
    giver = models.ForeignKey(WikiUser, on_delete=models.CASCADE, related_name='exchange_entries')
    receiver = models.ForeignKey(
        WikiUser, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    # Set when the giver opens theirs; until then the home page shows it.
    reveal_seen_at = models.DateTimeField(null=True, blank=True)
    # Their pick changed after they'd been dealt one (a redraw, or someone
    # slotted in or taken out next to them), so the home page says so.
    pick_changed = models.BooleanField(default=False)
    # Set when the giver opens the exchange page after it's over; from then
    # on the home page stops pinning it.
    finished_seen_at = models.DateTimeField(null=True, blank=True)
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['exchange', 'giver'], name='one_entry_per_exchange'),
        ]

    def __str__(self):
        return f'{self.giver} in {self.exchange}'


class ExchangeKeepApart(models.Model):
    """
    Two people in an exchange who shouldn't draw each other — spouses, say.
    It holds both ways, and every draw, late add and removal honours it. Only
    curators see these: a rule narrows down who someone might have drawn.

    Stored with the lower participant id first, so a pair has one row. Rows go
    with either participant, so leaving an exchange drops that person's rules.
    """

    exchange = models.ForeignKey(Exchange, on_delete=models.CASCADE, related_name='keep_apart')
    first = models.ForeignKey(ExchangeParticipant, on_delete=models.CASCADE, related_name='+')
    second = models.ForeignKey(ExchangeParticipant, on_delete=models.CASCADE, related_name='+')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['first', 'second'], name='one_rule_per_pair'),
        ]

    def __str__(self):
        return f'Keep-apart rule in {self.exchange}'


def letter_image_storage():
    """Where letter photos live: the default storage (S3 in prod, see
    STORAGES in settings). Kept as a function because migration 0030 names it.

    Photos are never linked directly — gift/exchange_views.py serves them only
    to people allowed to see them.
    """
    from django.core.files.storage import default_storage

    return default_storage


def letter_image_path(instance, filename):
    import uuid

    # Random, so the name says nothing about who it's from or for
    return f'exchange-letters/{uuid.uuid4().hex}.jpg'


class ExchangeLetter(models.Model):
    """
    A letter from a giver to the person they drew. Only its author can read it
    until the organizer delivers the exchange's letters; then its receiver can
    too. Nobody else, ever — keep the body out of __str__, admin and messages.

    The receiver is stored here rather than read from the draw, so a letter
    can never land with someone it wasn't written for.
    """

    MAX_LENGTH = 4000

    exchange = models.ForeignKey(Exchange, on_delete=models.CASCADE, related_name='letters')
    author = models.ForeignKey(WikiUser, on_delete=models.CASCADE, related_name='+')
    receiver = models.ForeignKey(WikiUser, on_delete=models.CASCADE, related_name='exchange_letters')
    body = models.TextField(max_length=MAX_LENGTH, blank=True)
    # A photo or scan: a handwritten letter, a poem, a drawing
    image = models.ImageField(
        upload_to=letter_image_path, storage=letter_image_storage, blank=True, null=True
    )
    # The display board needs both: the writer's yes when writing, and the
    # reader's yes after reading
    shareable = models.BooleanField(default=False)
    shared_by_receiver = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['exchange', 'author'], name='one_letter_per_author'),
        ]

    def __str__(self):
        return f'Letter in {self.exchange}'
