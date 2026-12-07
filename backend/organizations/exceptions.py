
class OrganizationError(Exception):
    """Base exception for organization business operations."""

    pass


class AuthenticationRequiredError(OrganizationError):
    """Raised when an authenticated user is required."""

    pass


class InactiveUserError(OrganizationError):
    """Raised when the user account is inactive."""

    pass


class EmailNotVerifiedError(OrganizationError):
    """Raised when the user's email is not verified."""

    pass


class InvalidOrganizationNameError(OrganizationError):
    """Raised when an organization name is invalid."""

    pass


class InvalidOrganizationCreatorError(OrganizationError):
    """Raised when the organization creator is not a persisted user."""

    pass


class SlugGenerationError(OrganizationError):
    """Raised when an available organization slug cannot be generated."""

    pass


class OrganizationNotFoundError(OrganizationError):
    """Raised when the requested organization does not exist."""

    pass


class InactiveOrganizationError(OrganizationError):
    """Raised when an organization is inactive."""

    pass


class MembershipError(OrganizationError):
    """Base exception for organization membership operations."""

    pass


class MembershipPermissionDeniedError(MembershipError):
    """Raised when a user cannot manage organization memberships."""

    pass


class InvalidMembershipRoleError(MembershipError):
    """Raised when an invalid membership role is provided."""

    pass


class InvalidMembershipUserError(MembershipError):
    """Raised when the target membership user is invalid."""

    pass


class MembershipAlreadyExistsError(MembershipError):
    """Raised when a user already has an organization membership."""

    pass


class MembershipNotFoundError(MembershipError):
    """Raised when the requested membership does not exist."""

    pass


class InactiveMembershipError(MembershipError):
    """Raised when an operation requires an active membership."""

    pass


class MembershipAlreadyActiveError(MembershipError):
    """Raised when a membership is already active."""

    pass


class LastActiveOwnerError(MembershipError):
    """Raised when an operation would remove the last eligible owner."""

    pass
