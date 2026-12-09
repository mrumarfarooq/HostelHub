from uuid import UUID

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils.text import slugify

from .exceptions import (
    AuthenticationRequiredError,
    EmailNotVerifiedError,
    InactiveMembershipError,
    InactiveOrganizationError,
    InactiveUserError,
    InvalidMembershipRoleError,
    InvalidMembershipUserError,
    InvalidOrganizationCreatorError,
    InvalidOrganizationNameError,
    LastActiveOwnerError,
    MembershipAlreadyExistsError,
    MembershipNotFoundError,
    MembershipPermissionDeniedError,
    OrganizationNotFoundError,
    SlugGenerationError,
)
from .models import Organization, OrganizationMembership

ORGANIZATION_SLUG_CONSTRAINT = "organizations_organization_slug_key"

MAX_SLUG_CANDIDATES = 1000
MAX_SLUG_INSERT_ATTEMPTS = 5


def _validate_organization_creator(*, user):
    """Validate whether a user is eligible to create an organization."""

    if not user.is_authenticated:
        raise AuthenticationRequiredError(
            "Authentication is required to create an organization."
        )

    if not user.is_active:
        raise InactiveUserError(
            "Inactive users cannot create organizations."
        )

    if not user.is_email_verified:
        raise EmailNotVerifiedError(
            "Email verification is required to create an organization."
        )


def _get_locked_organization_creator(*, user):
    """Fetch, lock and validate the persisted organization creator."""

    if not getattr(user, "is_authenticated", False):
        raise AuthenticationRequiredError(
            "Authentication is required to create an organization."
        )

    User = get_user_model()

    if (
        not isinstance(user, User)
        or user.pk is None
        or user._state.adding
    ):
        raise InvalidOrganizationCreatorError(
            "Organization creator must be a persisted user."
        )

    try:
        locked_user = User.objects.select_for_update().get(
            pk=user.pk
        )
    except User.DoesNotExist as exc:
        raise InvalidOrganizationCreatorError(
            "Organization creator does not exist."
        ) from exc

    _validate_organization_creator(user=locked_user)

    return locked_user


def _validate_organization_name(*, name):
    """Validate and return a normalized organization name."""

    if not isinstance(name, str):
        raise InvalidOrganizationNameError(
            "Organization name must be a string."
        )

    name = name.strip()

    if not name:
        raise InvalidOrganizationNameError(
            "Organization name is required."
        )

    if "\x00" in name:
        raise InvalidOrganizationNameError(
            "Organization name cannot contain null characters."
        )

    max_length = Organization._meta.get_field("name").max_length

    if len(name) > max_length:
        raise InvalidOrganizationNameError(
            f"Organization name cannot exceed {max_length} characters."
        )

    return name


def _build_slug_candidate(*, base_slug, suffix, max_length):
    """Build a slug candidate within the model's length limit."""

    available_length = max_length - len(suffix)

    if available_length < 1:
        raise ValueError("Slug suffix exceeds the available length.")

    return base_slug[:available_length].rstrip("-_") + suffix


def _generate_unique_slug(*, name):
    """Find an available organization slug candidate."""

    name = _validate_organization_name(name=name)

    max_length = Organization._meta.get_field("slug").max_length

    base_slug = slugify(name) or "organization"

    for number in range(1, MAX_SLUG_CANDIDATES + 1):
        suffix = "" if number == 1 else f"-{number}"

        candidate = _build_slug_candidate(
            base_slug=base_slug,
            suffix=suffix,
            max_length=max_length,
        )

        if not Organization.objects.filter(slug=candidate).exists():
            return candidate

    raise SlugGenerationError(
        "Unable to generate an available organization slug."
    )


def _is_organization_slug_collision(*, error):
    """Return whether an integrity error is a slug uniqueness violation."""

    cause = error.__cause__

    sqlstate = getattr(cause, "sqlstate", None)
    diagnostics = getattr(cause, "diag", None)

    constraint_name = getattr(
        diagnostics,
        "constraint_name",
        None,
    )

    table_name = getattr(
        diagnostics,
        "table_name",
        None,
    )

    return (
        sqlstate == "23505"
        and constraint_name == ORGANIZATION_SLUG_CONSTRAINT
        and table_name == Organization._meta.db_table
    )


def _create_organization_with_unique_slug(*, name):
    """Create an organization with bounded slug collision retries."""

    for attempt in range(1, MAX_SLUG_INSERT_ATTEMPTS + 1):
        slug = _generate_unique_slug(name=name)

        try:
            with transaction.atomic():
                organization = Organization.objects.create(
                    name=name,
                    slug=slug,
                )

            return organization

        except IntegrityError as error:
            if not _is_organization_slug_collision(error=error):
                raise

            if attempt == MAX_SLUG_INSERT_ATTEMPTS:
                raise SlugGenerationError(
                    "Unable to create an organization with a unique slug."
                ) from error


def create_organization(*, user, name):
    """Create an organization and its initial owner atomically."""

    name = _validate_organization_name(name=name)

    with transaction.atomic():
        creator = _get_locked_organization_creator(
            user=user
        )

        organization = _create_organization_with_unique_slug(
            name=name
        )

        OrganizationMembership.objects.create(
            user=creator,
            organization=organization,
            role=OrganizationMembership.Role.OWNER,
        )

    return organization


def _validate_membership_role(*, role):
    """Validate and return a supported organization membership role."""

    if not isinstance(role, str):
        raise InvalidMembershipRoleError(
            "Membership role must be a string."
        )

    if role not in OrganizationMembership.Role.values:
        raise InvalidMembershipRoleError(
            "Membership role must be OWNER or MANAGER."
        )

    return role


def _validate_membership_account(*, user):
    """Validate account eligibility for membership operations."""

    if not user.is_active:
        raise InactiveUserError(
            "Inactive accounts cannot participate in membership operations."
        )

    if not user.is_email_verified:
        raise EmailNotVerifiedError(
            "Email verification is required for membership operations."
        )


def _validate_membership_user_reference(*, user):
    """Validate a persisted user reference for membership operations."""

    User = get_user_model()

    if (
        not isinstance(user, User)
        or user.pk is None
        or user._state.adding
    ):
        raise InvalidMembershipUserError(
            "Membership operations require a persisted user."
        )

    return user.pk


def _validate_membership_actor(*, actor):
    """Validate the authenticated membership operation actor."""

    if not getattr(actor, "is_authenticated", False):
        raise AuthenticationRequiredError(
            "Authentication is required for membership operations."
        )

    return _validate_membership_user_reference(user=actor)


def _lock_membership_users(*, actor, target_user):
    """Fetch and lock membership users in deterministic UUID order.

    Invalid or missing target users are returned as None so that
    the caller can verify owner authorization before raising
    target-specific validation errors.
    """

    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(
            "Membership user locking requires an atomic transaction."
        )

    actor_id = _validate_membership_actor(actor=actor)

    try:
        target_user_id = _validate_membership_user_reference(
            user=target_user
        )

    except InvalidMembershipUserError:
        target_user_id = None

    User = get_user_model()

    user_ids = {actor_id}

    if target_user_id is not None:
        user_ids.add(target_user_id)

    locked_users = {
        user.pk: user
        for user in (
            User.objects
            .select_for_update()
            .filter(pk__in=user_ids)
            .order_by("pk")
        )
    }

    if actor_id not in locked_users:
        raise InvalidMembershipUserError(
            "Membership actor does not exist."
        )

    locked_actor = locked_users[actor_id]

    _validate_membership_account(user=locked_actor)

    locked_target = locked_users.get(target_user_id)

    return locked_actor, locked_target


def _get_locked_organization(*, organization):
    """Fetch, lock and validate a persisted organization."""

    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(
            "Organization locking requires an atomic transaction."
        )

    if (
        not isinstance(organization, Organization)
        or organization.pk is None
        or organization._state.adding
    ):
        raise OrganizationNotFoundError(
            "A persisted organization is required."
        )

    try:
        locked_organization = (
            Organization.objects
            .select_for_update()
            .get(pk=organization.pk)
        )

    except Organization.DoesNotExist as exc:
        raise OrganizationNotFoundError(
            "The requested organization does not exist."
        ) from exc

    if not locked_organization.is_active:
        raise InactiveOrganizationError(
            "Membership operations require an active organization."
        )

    return locked_organization


def _get_authorized_owner(*, actor, organization):
    """Return the active owner membership for locked user and organization.

    The caller must retrieve and lock the actor and organization
    within the same atomic transaction before calling this helper.
    """

    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(
            "Owner authorization requires an atomic transaction."
        )

    try:
        owner_membership = OrganizationMembership.objects.get(
            user_id=actor.pk,
            organization_id=organization.pk,
            role=OrganizationMembership.Role.OWNER,
            is_active=True,
        )

    except OrganizationMembership.DoesNotExist as exc:
        raise MembershipPermissionDeniedError(
            "You do not have permission to manage "
            "memberships in this organization."
        ) from exc

    return owner_membership


def _get_organization_membership(*, organization, membership_id):
    """Retrieve a membership within the authorized organization.

    The caller must lock the organization and verify owner
    authorization within the same atomic transaction.
    """

    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(
            "Membership lookup requires an atomic transaction."
        )

    if not isinstance(membership_id, (UUID, str)):
        raise MembershipNotFoundError(
            "The requested membership does not exist."
        )

    try:
        membership_id = UUID(str(membership_id))

    except ValueError as exc:
        raise MembershipNotFoundError(
            "The requested membership does not exist."
        ) from exc

    try:
        membership = OrganizationMembership.objects.get(
            pk=membership_id,
            organization_id=organization.pk,
        )

    except OrganizationMembership.DoesNotExist as exc:
        raise MembershipNotFoundError(
            "The requested membership does not exist."
        ) from exc

    return membership


def _find_membership_target_user(
    *,
    organization,
    membership_id,
):
    """Identify a target user before acquiring membership locks.

    This preliminary lookup does not authorize the operation.

    Invalid or missing memberships return None so that the
    caller can verify owner authorization before exposing
    membership-specific errors.
    """

    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(
            "Target membership lookup requires "
            "an atomic transaction."
        )

    if (
        not isinstance(organization, Organization)
        or organization.pk is None
        or organization._state.adding
    ):
        return None

    if not isinstance(membership_id, (UUID, str)):
        return None

    try:
        membership_id = UUID(str(membership_id))

    except ValueError:
        return None

    membership = (
        OrganizationMembership.objects
        .select_related("user")
        .filter(
            pk=membership_id,
            organization_id=organization.pk,
        )
        .first()
    )

    if membership is None:
        return None

    return membership.user


def _ensure_another_eligible_owner_exists(
    *,
    organization,
    excluded_membership_id,
):
    """Ensure an organization retains another eligible owner.

    The caller must lock the organization and verify owner
    authorization within the same atomic transaction.
    """

    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(
            "Last-owner validation requires "
            "an atomic transaction."
        )

    another_owner_exists = (
        OrganizationMembership.objects
        .filter(
            organization_id=organization.pk,
            role=OrganizationMembership.Role.OWNER,
            is_active=True,
            user__is_active=True,
            user__is_email_verified=True,
        )
        .exclude(pk=excluded_membership_id)
        .exists()
    )

    if not another_owner_exists:
        raise LastActiveOwnerError(
            "The organization must retain at least "
            "one eligible active owner."
        )


def _ensure_membership_does_not_exist(
    *,
    organization,
    user,
):
    """Reject duplicate active or inactive memberships.

    The caller must verify owner authorization and lock
    the organization within the same atomic transaction
    before calling this helper.
    """

    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(
            "Duplicate membership validation requires "
            "an atomic transaction."
        )

    if OrganizationMembership.objects.filter(
        organization_id=organization.pk,
        user_id=user.pk,
    ).exists():
        raise MembershipAlreadyExistsError(
            "This user already has a membership "
            "in this organization."
        )


def add_organization_membership(
    *,
    actor,
    organization,
    target_user,
    role,
):
    """Create an active membership in an authorized organization.

    This internal service must be called by a trusted workflow.
    Invitation acceptance and consent are handled separately.
    """

    with transaction.atomic():

        locked_actor, locked_target = _lock_membership_users(
            actor=actor,
            target_user=target_user,
        )

        locked_organization = _get_locked_organization(
            organization=organization,
        )

        _get_authorized_owner(
            actor=locked_actor,
            organization=locked_organization,
        )

        if locked_target is None:
            raise InvalidMembershipUserError(
                "Target membership user does not exist."
            )

        _validate_membership_account(
            user=locked_target,
        )

        validated_role = _validate_membership_role(
            role=role,
        )

        _ensure_membership_does_not_exist(
            organization=locked_organization,
            user=locked_target,
        )

        membership = OrganizationMembership.objects.create(
            organization=locked_organization,
            user=locked_target,
            role=validated_role,
            is_active=True,
        )

        return membership


def change_organization_membership_role(
    *,
    actor,
    organization,
    membership_id,
    new_role,
):
    """Change an active membership's role atomically.

    Promotions require an eligible target account.
    Demotions must preserve another eligible owner.
    Repeated requests for the current role are no-ops.
    """

    with transaction.atomic():

        _validate_membership_actor(actor=actor)

        target_user = _find_membership_target_user(
            organization=organization,
            membership_id=membership_id,
        )

        locked_actor, locked_target = _lock_membership_users(
            actor=actor,
            target_user=target_user,
        )

        locked_organization = _get_locked_organization(
            organization=organization,
        )

        _get_authorized_owner(
            actor=locked_actor,
            organization=locked_organization,
        )

        membership = _get_organization_membership(
            organization=locked_organization,
            membership_id=membership_id,
        )

        if (
            locked_target is None
            or membership.user_id != locked_target.pk
        ):
            raise MembershipNotFoundError(
                "The requested membership could not "
                "be safely resolved."
            )

        if not membership.is_active:
            raise InactiveMembershipError(
                "Only active memberships can change roles."
            )

        validated_role = _validate_membership_role(
            role=new_role,
        )

        if membership.role == validated_role:
            return membership

        if validated_role == OrganizationMembership.Role.OWNER:
            _validate_membership_account(
                user=locked_target,
            )

        elif membership.role == OrganizationMembership.Role.OWNER:
            _ensure_another_eligible_owner_exists(
                organization=locked_organization,
                excluded_membership_id=membership.pk,
            )

        membership.role = validated_role

        membership.save(
            update_fields=["role", "updated_at"],
        )

        return membership
