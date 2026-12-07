from django.contrib import admin

from .models import Organization, OrganizationMembership


class SuperuserReadOnlyAdmin(admin.ModelAdmin):
    actions = None

    def has_module_permission(self, request):
        return (
            request.user.is_active
            and request.user.is_staff
            and request.user.is_superuser
        )

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Organization)
class OrganizationAdmin(SuperuserReadOnlyAdmin):
    list_display = (
        "name",
        "slug",
        "is_active",
        "created_at",
        "updated_at",
    )

    list_filter = (
        "is_active",
        "created_at",
    )

    search_fields = (
        "name",
        "slug",
    )

    ordering = ("name",)

    readonly_fields = (
        "id",
        "name",
        "slug",
        "is_active",
        "created_at",
        "updated_at",
    )


@admin.register(OrganizationMembership)
class OrganizationMembershipAdmin(SuperuserReadOnlyAdmin):
    list_display = (
        "user",
        "organization",
        "role",
        "is_active",
        "created_at",
        "updated_at",
    )

    list_filter = (
        "role",
        "is_active",
        "created_at",
    )

    search_fields = (
        "user__email",
        "organization__name",
        "organization__slug",
    )

    list_select_related = (
        "user",
        "organization",
    )

    ordering = ("-created_at",)

    readonly_fields = (
        "id",
        "user",
        "organization",
        "role",
        "is_active",
        "created_at",
        "updated_at",
    )
