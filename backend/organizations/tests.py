from .exceptions import (
    AuthenticationRequiredError,
    EmailNotVerifiedError,
    InactiveOrganizationError,
    InactiveUserError,
    InvalidMembershipRoleError,
    InvalidMembershipUserError,
    MembershipAlreadyExistsError,
    MembershipPermissionDeniedError,
    OrganizationNotFoundError,
    SlugGenerationError,
)
from django.contrib.auth.models import AnonymousUser
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, local
from unittest.mock import patch
from uuid import UUID

from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase

from .models import Organization, OrganizationMembership
from .services import (
    add_organization_membership,
    create_organization,
    _generate_unique_slug,
    _is_organization_slug_collision,
)


User = get_user_model()


class OrganizationCreationTransactionTests(TransactionTestCase):
    """Test real organization creation transaction boundaries."""

    def setUp(self):
        self.creator = User.objects.create_user(
            email="transaction-owner@example.com",
            is_active=True,
            is_email_verified=True,
        )

    def test_concurrent_creation_with_same_organization_name(self):
        second_creator = User.objects.create_user(
            email="second-owner@example.com",
            is_active=True,
            is_email_verified=True,
        )

        barrier = Barrier(2)
        thread_state = local()

        def synchronized_slug_generator(*, name):
            candidate = _generate_unique_slug(name=name)

            if not getattr(thread_state, "first_attempt_done", False):
                thread_state.first_attempt_done = True

                if candidate != "royal-stay":
                    raise AssertionError(
                        f"Unexpected initial slug: {candidate}"
                    )

                barrier.wait(timeout=10)

            return candidate

        def create_organization_in_thread(user_id):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '10s'")
                    cursor.execute("SET statement_timeout = '15s'")

                    cursor.execute("SELECT pg_backend_pid()")
                    backend_pid = cursor.fetchone()[0]

                creator = User.objects.get(pk=user_id)

                organization = create_organization(
                    user=creator,
                    name="Royal Stay",
                )

                return (
                    user_id,
                    organization.pk,
                    organization.slug,
                    backend_pid,
                )

            finally:
                connections.close_all()

        with patch(
            "organizations.services._generate_unique_slug",
            side_effect=synchronized_slug_generator,
        ) as mocked_generator:

            with patch(
                "organizations.services._is_organization_slug_collision",
                wraps=_is_organization_slug_collision,
            ) as mocked_detector:

                with ThreadPoolExecutor(max_workers=2) as executor:
                    first_future = executor.submit(
                        create_organization_in_thread,
                        self.creator.pk,
                    )

                    second_future = executor.submit(
                        create_organization_in_thread,
                        second_creator.pk,
                    )

                    first_result = first_future.result(timeout=30)
                    second_result = second_future.result(timeout=30)

                self.assertEqual(mocked_generator.call_count, 3)
                mocked_detector.assert_called_once()

                actual_error = (
                    mocked_detector.call_args.kwargs["error"]
                )

                self.assertTrue(
                    _is_organization_slug_collision(
                        error=actual_error
                    )
                )

        self.assertNotEqual(first_result[3], second_result[3])

        self.assertNotEqual(first_result[1], second_result[1])

        self.assertEqual(
            {first_result[2], second_result[2]},
            {"royal-stay", "royal-stay-2"},
        )

        self.assertEqual(Organization.objects.count(), 2)
        self.assertEqual(OrganizationMembership.objects.count(), 2)

        for user_id, organization_id, slug, backend_pid in (
            first_result,
            second_result,
        ):
            organization = Organization.objects.get(
                pk=organization_id
            )

            self.assertEqual(organization.name, "Royal Stay")
            self.assertEqual(organization.slug, slug)
            self.assertTrue(organization.is_active)

            membership = OrganizationMembership.objects.get(
                organization_id=organization_id
            )

            self.assertEqual(membership.user_id, user_id)
            self.assertEqual(
                membership.role,
                OrganizationMembership.Role.OWNER,
            )
            self.assertTrue(membership.is_active)

    def test_organization_and_owner_membership_are_committed(self):
        self.assertTrue(transaction.get_autocommit())
        self.assertFalse(connection.in_atomic_block)

        organization = create_organization(
            user=self.creator,
            name="Royal Stay",
        )

        self.assertFalse(connection.in_atomic_block)
        self.assertTrue(transaction.get_autocommit())

        organization_id = organization.pk
        creator_id = self.creator.pk

        def read_committed_records():
            try:
                organization_exists = Organization.objects.filter(
                    pk=organization_id,
                    slug="royal-stay",
                    is_active=True,
                ).exists()

                membership_exists = (
                    OrganizationMembership.objects.filter(
                        organization_id=organization_id,
                        user_id=creator_id,
                        role=OrganizationMembership.Role.OWNER,
                        is_active=True,
                    ).exists()
                )

                return organization_exists, membership_exists

            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(read_committed_records)

            organization_exists, membership_exists = future.result(
                timeout=10
            )

        self.assertTrue(organization_exists)
        self.assertTrue(membership_exists)

        self.assertEqual(Organization.objects.count(), 1)
        self.assertEqual(OrganizationMembership.objects.count(), 1)


class OrganizationSlugGenerationTests(TestCase):
    """Test bounded organization slug candidate generation."""

    def setUp(self):
        self.creator = User.objects.create_user(
            email="slug-limit-owner@example.com",
            is_active=True,
            is_email_verified=True,
        )

        for _ in range(3):
            create_organization(
                user=self.creator,
                name="Royal Stay",
            )

    def test_slug_candidate_search_exhaustion(self):
        with patch(
            "organizations.services.MAX_SLUG_CANDIDATES",
            3,
        ):
            with self.assertNumQueries(3):
                with self.assertRaisesMessage(
                    SlugGenerationError,
                    "Unable to generate an available organization slug.",
                ):
                    _generate_unique_slug(name="Royal Stay")

    def test_organization_creation_fails_when_candidates_are_exhausted(self):
        with patch(
            "organizations.services.MAX_SLUG_CANDIDATES",
            3,
        ):
            with self.assertRaises(SlugGenerationError):
                create_organization(
                    user=self.creator,
                    name="Royal Stay",
                )

        self.assertEqual(Organization.objects.count(), 3)
        self.assertEqual(OrganizationMembership.objects.count(), 3)

        self.assertEqual(
            set(
                Organization.objects.values_list(
                    "slug",
                    flat=True,
                )
            ),
            {
                "royal-stay",
                "royal-stay-2",
                "royal-stay-3",
            },
        )

        self.assertEqual(
            OrganizationMembership.objects.filter(
                user=self.creator,
                role=OrganizationMembership.Role.OWNER,
                is_active=True,
            ).count(),
            3,
        )

        self.assertFalse(
            Organization.objects.filter(
                slug="royal-stay-4"
            ).exists()
        )


class OrganizationMembershipCreationTests(TestCase):
    """Test successful organization membership creation."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            email="membership-owner@example.com",
            is_email_verified=True,
        )

        cls.target_user = User.objects.create_user(
            email="membership-target@example.com",
            is_email_verified=True,
        )

        cls.organization = create_organization(
            user=cls.owner,
            name="Royal Stay",
        )

    def test_owner_can_add_manager(self):
        membership = add_organization_membership(
            actor=self.owner,
            organization=self.organization,
            target_user=self.target_user,
            role=OrganizationMembership.Role.MANAGER,
        )

        self.assertIsInstance(
            membership,
            OrganizationMembership,
        )

        membership.refresh_from_db()

        self.assertEqual(
            membership.user_id,
            self.target_user.pk,
        )

        self.assertEqual(
            membership.organization_id,
            self.organization.pk,
        )

        self.assertEqual(
            membership.role,
            OrganizationMembership.Role.MANAGER,
        )

        self.assertTrue(membership.is_active)

        self.assertEqual(
            OrganizationMembership.objects.count(),
            2,
        )

    def test_owner_can_add_another_owner(self):
        membership = add_organization_membership(
            actor=self.owner,
            organization=self.organization,
            target_user=self.target_user,
            role=OrganizationMembership.Role.OWNER,
        )

        membership.refresh_from_db()

        self.assertEqual(
            membership.role,
            OrganizationMembership.Role.OWNER,
        )

        self.assertEqual(
            membership.user_id,
            self.target_user.pk,
        )

        self.assertTrue(membership.is_active)

        self.assertEqual(
            OrganizationMembership.objects.filter(
                organization=self.organization,
                role=OrganizationMembership.Role.OWNER,
                is_active=True,
            ).count(),
            2,
        )

    def test_user_can_join_multiple_organizations(self):
        other_organization = create_organization(
            user=self.owner,
            name="Other Hostel",
        )

        first_membership = add_organization_membership(
            actor=self.owner,
            organization=self.organization,
            target_user=self.target_user,
            role=OrganizationMembership.Role.MANAGER,
        )

        second_membership = add_organization_membership(
            actor=self.owner,
            organization=other_organization,
            target_user=self.target_user,
            role=OrganizationMembership.Role.OWNER,
        )

        self.assertNotEqual(
            first_membership.pk,
            second_membership.pk,
        )

        self.assertEqual(
            OrganizationMembership.objects.filter(
                user=self.target_user,
            ).count(),
            2,
        )

        self.assertEqual(
            set(
                OrganizationMembership.objects.filter(
                    user=self.target_user,
                ).values_list(
                    "organization_id",
                    "role",
                )
            ),
            {
                (
                    self.organization.pk,
                    OrganizationMembership.Role.MANAGER,
                ),
                (
                    other_organization.pk,
                    OrganizationMembership.Role.OWNER,
                ),
            },
        )

    def test_membership_uuid_and_timestamps_generated(self):
        membership = add_organization_membership(
            actor=self.owner,
            organization=self.organization,
            target_user=self.target_user,
            role=OrganizationMembership.Role.MANAGER,
        )

        membership.refresh_from_db()

        self.assertIsInstance(membership.pk, UUID)

        self.assertIsNotNone(membership.created_at)
        self.assertIsNotNone(membership.updated_at)

        self.assertLessEqual(
            membership.created_at,
            membership.updated_at,
        )

    def test_existing_owner_membership_remains_unchanged(self):
        owner_membership = OrganizationMembership.objects.get(
            organization=self.organization,
            user=self.owner,
        )

        before = OrganizationMembership.objects.values().get(
            pk=owner_membership.pk,
        )

        add_organization_membership(
            actor=self.owner,
            organization=self.organization,
            target_user=self.target_user,
            role=OrganizationMembership.Role.MANAGER,
        )

        after = OrganizationMembership.objects.values().get(
            pk=owner_membership.pk,
        )

        self.assertEqual(before, after)


class OrganizationMembershipAuthorizationTests(TestCase):
    """Test membership authorization and tenant isolation."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            email="authorization-owner@example.com",
            is_email_verified=True,
        )

        cls.manager = User.objects.create_user(
            email="authorization-manager@example.com",
            is_email_verified=True,
        )

        cls.outsider = User.objects.create_user(
            email="authorization-outsider@example.com",
            is_email_verified=True,
        )

        cls.foreign_owner = User.objects.create_user(
            email="foreign-owner@example.com",
            is_email_verified=True,
        )

        cls.target_user = User.objects.create_user(
            email="authorization-target@example.com",
            is_email_verified=True,
        )

        cls.platform_admin = User.objects.create_superuser(
            email="platform-admin@example.com",
            password="TestOnlyPassword!123",
            is_email_verified=True,
        )

        cls.organization = create_organization(
            user=cls.owner,
            name="Royal Stay",
        )

        cls.other_organization = create_organization(
            user=cls.foreign_owner,
            name="City Residency",
        )

        add_organization_membership(
            actor=cls.owner,
            organization=cls.organization,
            target_user=cls.manager,
            role=OrganizationMembership.Role.MANAGER,
        )

    def assert_membership_creation_rejected(
        self,
        *,
        actor,
        target_user,
        expected_error,
    ):
        before = list(
            OrganizationMembership.objects
            .order_by("pk")
            .values()
        )

        with self.assertRaises(expected_error):
            add_organization_membership(
                actor=actor,
                organization=self.organization,
                target_user=target_user,
                role=OrganizationMembership.Role.MANAGER,
            )

        after = list(
            OrganizationMembership.objects
            .order_by("pk")
            .values()
        )

        self.assertEqual(before, after)

    def test_anonymous_actor_cannot_add_membership(self):
        self.assert_membership_creation_rejected(
            actor=AnonymousUser(),
            target_user=self.target_user,
            expected_error=AuthenticationRequiredError,
        )

    def test_manager_cannot_add_membership(self):
        self.assert_membership_creation_rejected(
            actor=self.manager,
            target_user=self.target_user,
            expected_error=MembershipPermissionDeniedError,
        )

    def test_outsider_cannot_add_membership(self):
        self.assert_membership_creation_rejected(
            actor=self.outsider,
            target_user=self.target_user,
            expected_error=MembershipPermissionDeniedError,
        )

    def test_foreign_owner_cannot_add_membership(self):
        self.assert_membership_creation_rejected(
            actor=self.foreign_owner,
            target_user=self.target_user,
            expected_error=MembershipPermissionDeniedError,
        )

    def test_platform_admin_has_no_implicit_owner_access(self):
        self.assert_membership_creation_rejected(
            actor=self.platform_admin,
            target_user=self.target_user,
            expected_error=MembershipPermissionDeniedError,
        )

    def test_inactive_owner_membership_cannot_add_membership(self):
        OrganizationMembership.objects.filter(
            organization=self.organization,
            user=self.owner,
        ).update(is_active=False)

        self.assert_membership_creation_rejected(
            actor=self.owner,
            target_user=self.target_user,
            expected_error=MembershipPermissionDeniedError,
        )

    def test_unauthorized_actor_cannot_discover_missing_target(self):
        for actor in (
            self.manager,
            self.outsider,
            self.foreign_owner,
            self.platform_admin,
        ):
            with self.subTest(actor=actor.email):
                self.assert_membership_creation_rejected(
                    actor=actor,
                    target_user=None,
                    expected_error=MembershipPermissionDeniedError,
                )

    def test_authorized_owner_receives_missing_target_error(self):
        self.assert_membership_creation_rejected(
            actor=self.owner,
            target_user=None,
            expected_error=InvalidMembershipUserError,
        )


class OrganizationMembershipValidationTests(TestCase):
    """Test membership creation business validation."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            email="validation-owner@example.com",
            is_email_verified=True,
        )

        cls.target_user = User.objects.create_user(
            email="validation-target@example.com",
            is_email_verified=True,
        )

        cls.organization = create_organization(
            user=cls.owner,
            name="Royal Stay",
        )

    def assert_creation_rejected(
        self,
        *,
        expected_error,
        **overrides,
    ):
        arguments = {
            "actor": self.owner,
            "organization": self.organization,
            "target_user": self.target_user,
            "role": OrganizationMembership.Role.MANAGER,
        }

        arguments.update(overrides)

        before = list(
            OrganizationMembership.objects
            .order_by("pk")
            .values()
        )

        with self.assertRaises(expected_error):
            add_organization_membership(**arguments)

        after = list(
            OrganizationMembership.objects
            .order_by("pk")
            .values()
        )

        self.assertEqual(before, after)

    def test_active_duplicate_membership_rejected(self):
        add_organization_membership(
            actor=self.owner,
            organization=self.organization,
            target_user=self.target_user,
            role=OrganizationMembership.Role.MANAGER,
        )

        self.assert_creation_rejected(
            expected_error=MembershipAlreadyExistsError,
        )

    def test_inactive_duplicate_membership_rejected(self):
        membership = add_organization_membership(
            actor=self.owner,
            organization=self.organization,
            target_user=self.target_user,
            role=OrganizationMembership.Role.MANAGER,
        )

        OrganizationMembership.objects.filter(
            pk=membership.pk,
        ).update(is_active=False)

        self.assert_creation_rejected(
            expected_error=MembershipAlreadyExistsError,
        )

    def test_owner_cannot_add_himself_again(self):
        self.assert_creation_rejected(
            target_user=self.owner,
            expected_error=MembershipAlreadyExistsError,
        )

    def test_invalid_membership_roles_rejected(self):
        for role in (
            "ADMIN",
            "RESIDENT",
            "manager",
            "owner",
            "",
            None,
            123,
            True,
            [],
            {},
        ):
            with self.subTest(role=role):
                self.assert_creation_rejected(
                    role=role,
                    expected_error=InvalidMembershipRoleError,
                )

    def test_inactive_target_account_rejected(self):
        User.objects.filter(
            pk=self.target_user.pk,
        ).update(is_active=False)

        self.assert_creation_rejected(
            expected_error=InactiveUserError,
        )

    def test_unverified_target_account_rejected(self):
        User.objects.filter(
            pk=self.target_user.pk,
        ).update(is_email_verified=False)

        self.assert_creation_rejected(
            expected_error=EmailNotVerifiedError,
        )

    def test_unsaved_target_account_rejected(self):
        unsaved_user = User(
            email="unsaved-target@example.com",
            is_email_verified=True,
        )

        self.assert_creation_rejected(
            target_user=unsaved_user,
            expected_error=InvalidMembershipUserError,
        )

    def test_deleted_target_account_rejected(self):
        stale_user = User.objects.get(
            pk=self.target_user.pk,
        )

        User.objects.filter(
            pk=stale_user.pk,
        ).delete()

        self.assert_creation_rejected(
            target_user=stale_user,
            expected_error=InvalidMembershipUserError,
        )

    def test_inactive_actor_account_rejected(self):
        User.objects.filter(
            pk=self.owner.pk,
        ).update(is_active=False)

        self.assert_creation_rejected(
            expected_error=InactiveUserError,
        )

    def test_unverified_actor_account_rejected(self):
        User.objects.filter(
            pk=self.owner.pk,
        ).update(is_email_verified=False)

        self.assert_creation_rejected(
            expected_error=EmailNotVerifiedError,
        )

    def test_inactive_organization_rejected(self):
        Organization.objects.filter(
            pk=self.organization.pk,
        ).update(is_active=False)

        self.assert_creation_rejected(
            expected_error=InactiveOrganizationError,
        )

    def test_unsaved_organization_rejected(self):
        unsaved_organization = Organization(
            name="Unsaved Hostel",
            slug="unsaved-hostel",
        )

        self.assert_creation_rejected(
            organization=unsaved_organization,
            expected_error=OrganizationNotFoundError,
        )


class OrganizationMembershipTransactionTests(TransactionTestCase):
    """Test membership creation transaction boundaries."""

    def setUp(self):
        self.owner = User.objects.create_user(
            email="transaction-membership-owner@example.com",
            is_email_verified=True,
        )

        self.target_user = User.objects.create_user(
            email="transaction-membership-target@example.com",
            is_email_verified=True,
        )

        self.organization = create_organization(
            user=self.owner,
            name="Royal Stay",
        )

    def create_membership(self):
        return add_organization_membership(
            actor=self.owner,
            organization=self.organization,
            target_user=self.target_user,
            role=OrganizationMembership.Role.MANAGER,
        )

    def test_membership_creation_is_committed(self):
        self.assertTrue(transaction.get_autocommit())
        self.assertFalse(connection.in_atomic_block)

        membership = self.create_membership()

        self.assertTrue(transaction.get_autocommit())
        self.assertFalse(connection.in_atomic_block)

        membership_id = membership.pk
        organization_id = self.organization.pk
        target_user_id = self.target_user.pk

        def read_committed_membership():
            try:
                return OrganizationMembership.objects.filter(
                    pk=membership_id,
                    organization_id=organization_id,
                    user_id=target_user_id,
                    role=OrganizationMembership.Role.MANAGER,
                    is_active=True,
                ).exists()

            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                read_committed_membership,
            )

            membership_exists = future.result(timeout=10)

        self.assertTrue(membership_exists)

        self.assertEqual(
            OrganizationMembership.objects.count(),
            2,
        )

    def test_membership_insert_is_rolled_back_on_failure(self):
        before = list(
            OrganizationMembership.objects
            .order_by("pk")
            .values()
        )

        original_create = OrganizationMembership.objects.create

        inserted_ids = []

        def create_then_fail(**kwargs):
            membership = original_create(**kwargs)

            inserted_ids.append(membership.pk)

            raise RuntimeError(
                "Simulated failure after membership insertion."
            )

        with patch(
            "organizations.services."
            "OrganizationMembership.objects.create",
            side_effect=create_then_fail,
        ) as mocked_create:

            with self.assertRaisesMessage(
                RuntimeError,
                "Simulated failure after membership insertion.",
            ):
                self.create_membership()

            mocked_create.assert_called_once()

        self.assertEqual(len(inserted_ids), 1)

        self.assertFalse(
            OrganizationMembership.objects.filter(
                pk=inserted_ids[0],
            ).exists()
        )

        after = list(
            OrganizationMembership.objects
            .order_by("pk")
            .values()
        )

        self.assertEqual(before, after)

        self.assertTrue(transaction.get_autocommit())
        self.assertFalse(connection.in_atomic_block)

    def test_membership_rolls_back_with_outer_transaction(self):
        before = list(
            OrganizationMembership.objects
            .order_by("pk")
            .values()
        )

        membership_id = None

        with self.assertRaisesMessage(
            RuntimeError,
            "Simulated outer transaction failure.",
        ):
            with transaction.atomic():
                membership = self.create_membership()

                membership_id = membership.pk

                self.assertTrue(
                    OrganizationMembership.objects.filter(
                        pk=membership_id,
                    ).exists()
                )

                raise RuntimeError(
                    "Simulated outer transaction failure."
                )

        self.assertIsNotNone(membership_id)

        self.assertFalse(
            OrganizationMembership.objects.filter(
                pk=membership_id,
            ).exists()
        )

        after = list(
            OrganizationMembership.objects
            .order_by("pk")
            .values()
        )

        self.assertEqual(before, after)

        self.assertTrue(transaction.get_autocommit())
        self.assertFalse(connection.in_atomic_block)


    def test_concurrent_duplicate_membership_creation(self):
        second_owner = User.objects.create_user(
            email="concurrent-second-owner@example.com",
            is_email_verified=True,
        )

        add_organization_membership(
            actor=self.owner,
            organization=self.organization,
            target_user=second_owner,
            role=OrganizationMembership.Role.OWNER,
        )

        organization_id = self.organization.pk
        target_user_id = self.target_user.pk

        owners_before = list(
            OrganizationMembership.objects.filter(
                organization_id=organization_id,
                role=OrganizationMembership.Role.OWNER,
            ).order_by("pk").values()
        )

        barrier = Barrier(2)

        def add_membership_in_thread(actor_id):
            try:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SET lock_timeout = '10s'"
                    )

                    cursor.execute(
                        "SET statement_timeout = '15s'"
                    )

                    cursor.execute(
                        "SELECT pg_backend_pid()"
                    )

                    backend_pid = cursor.fetchone()[0]

                actor = User.objects.get(pk=actor_id)

                target_user = User.objects.get(
                    pk=target_user_id,
                )

                organization = Organization.objects.get(
                    pk=organization_id,
                )

                barrier.wait(timeout=10)

                try:
                    membership = add_organization_membership(
                        actor=actor,
                        organization=organization,
                        target_user=target_user,
                        role=OrganizationMembership.Role.MANAGER,
                    )

                except MembershipAlreadyExistsError:
                    return {
                        "status": "duplicate",
                        "membership_id": None,
                        "backend_pid": backend_pid,
                    }

                return {
                    "status": "created",
                    "membership_id": membership.pk,
                    "backend_pid": backend_pid,
                }

            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            first_future = executor.submit(
                add_membership_in_thread,
                self.owner.pk,
            )

            second_future = executor.submit(
                add_membership_in_thread,
                second_owner.pk,
            )

            first_result = first_future.result(timeout=30)
            second_result = second_future.result(timeout=30)

        self.assertNotEqual(
            first_result["backend_pid"],
            second_result["backend_pid"],
        )

        self.assertCountEqual(
            [
                first_result["status"],
                second_result["status"],
            ],
            ["created", "duplicate"],
        )

        created_result = next(
            result
            for result in (first_result, second_result)
            if result["status"] == "created"
        )

        memberships = OrganizationMembership.objects.filter(
            organization_id=organization_id,
            user_id=target_user_id,
        )

        self.assertEqual(memberships.count(), 1)

        membership = memberships.get()

        self.assertEqual(
            membership.pk,
            created_result["membership_id"],
        )

        self.assertEqual(
            membership.role,
            OrganizationMembership.Role.MANAGER,
        )

        self.assertTrue(membership.is_active)

        owners_after = list(
            OrganizationMembership.objects.filter(
                organization_id=organization_id,
                role=OrganizationMembership.Role.OWNER,
            ).order_by("pk").values()
        )

        self.assertEqual(owners_before, owners_after)

        self.assertEqual(
            OrganizationMembership.objects.count(),
            3,
        )
