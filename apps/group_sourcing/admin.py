from django.contrib import admin

from apps.group_sourcing.models import GroupOfferCandidate


@admin.register(GroupOfferCandidate)
class GroupOfferCandidateAdmin(admin.ModelAdmin):
    list_display = (
        'day', 'marketplace_code', 'item_key', 'title', 'status', 'score', 'source_count',
        'announced_price', 'verified_price', 'published_at',
    )
    list_filter = ('status', 'marketplace_code', 'day')
    search_fields = ('title', 'item_key')
    raw_id_fields = ('offer', 'delivery')
    readonly_fields = ('created_at', 'updated_at')
