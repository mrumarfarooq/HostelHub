from .exceptions import SlugGenerationError
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, local
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase

from .models import Organization, OrganizationMembership
from .services import (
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
