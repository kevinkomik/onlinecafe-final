"""Тесты управляющих команд: наполнение демо-данными и работа с фотографиями.

Команды скачивания фото в тестах **не ходят в сеть**: используется офлайн-режим,
который работает по уже скачанным файлам и манифесту photos.json.
"""

import json
import shutil
import tempfile
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings

from menu.models import Category, Dish

REAL_MEDIA = Path(__file__).resolve().parents[3] / "media"


class SeedDemoTests(TestCase):
    """Команда seed_demo наполняет базу демонстрационными данными."""

    def test_creates_categories_and_dishes(self):
        call_command("seed_demo", "--no-images", stdout=StringIO())
        self.assertGreater(Category.objects.count(), 0)
        self.assertGreater(Dish.objects.count(), 0)

    def test_creates_reviews_and_orders(self):
        from orders.models import Order
        from reviews.models import Review

        call_command("seed_demo", "--no-images", stdout=StringIO())
        self.assertGreater(Order.objects.count(), 0)
        self.assertGreater(Review.objects.count(), 0)

    def test_repeat_run_does_not_duplicate(self):
        """Повторный запуск не должен плодить дубликаты — команда идемпотентна."""
        call_command("seed_demo", "--no-images", stdout=StringIO())
        categories = Category.objects.count()
        dishes = Dish.objects.count()

        call_command("seed_demo", "--no-images", stdout=StringIO())

        self.assertEqual(Category.objects.count(), categories)
        self.assertEqual(Dish.objects.count(), dishes)

    def test_reset_clears_before_seeding(self):
        call_command("seed_demo", "--no-images", stdout=StringIO())
        first_count = Dish.objects.count()

        call_command("seed_demo", "--no-images", "--reset", stdout=StringIO())

        # после сброса данные созданы заново, а не удвоены
        self.assertEqual(Dish.objects.count(), first_count)

    def test_dishes_have_prices_and_categories(self):
        call_command("seed_demo", "--no-images", stdout=StringIO())
        for dish in Dish.objects.all()[:10]:
            self.assertIsNotNone(dish.category)
            self.assertGreater(dish.price, 0)

    def test_no_images_flag_leaves_image_empty(self):
        """С флагом --no-images фотографии не создаются и не скачиваются."""
        call_command("seed_demo", "--no-images", stdout=StringIO())
        with_images = Dish.objects.exclude(image="").exclude(image__isnull=True).count()
        self.assertEqual(with_images, 0)


class FetchDishPhotosTests(TestCase):
    """Команда fetch_dish_photos: офлайн-режим, манифест, холостой прогон."""

    def setUp(self):
        # работаем в копии media, чтобы не трогать настоящие фотографии проекта
        self.tmp = Path(tempfile.mkdtemp())
        self.media = self.tmp / "media"
        (self.media / "dishes").mkdir(parents=True, exist_ok=True)
        self.override = override_settings(MEDIA_ROOT=str(self.media))
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.addCleanup(shutil.rmtree, self.tmp, True)

        self.category = Category.objects.create(name="Тестовая категория")

    def _dish(self, name="Тестовое блюдо"):
        return Dish.objects.create(
            name=name, description="Описание", price=100, category=self.category
        )

    def _write_manifest(self, mapping):
        """Кладёт манифест и файлы-заглушки рядом с ним."""
        dishes_dir = self.media / "dishes"
        payload = {}
        for dish_name, filename in mapping.items():
            (dishes_dir / filename).write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 2048)
            payload[dish_name] = {"file": filename, "source": "тест"}
        (dishes_dir / "photos.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )

    def test_offline_without_manifest_does_not_fail(self):
        """Нет манифеста — команда не должна падать."""
        self._dish()
        call_command("fetch_dish_photos", "--offline", stdout=StringIO())

    def test_dry_run_changes_nothing(self):
        dish = self._dish("Американо")
        self._write_manifest({"Американо": "dish_americano.jpg"})

        call_command("fetch_dish_photos", "--all", "--offline", "--dry-run", stdout=StringIO())

        dish.refresh_from_db()
        self.assertFalse(dish.image, "холостой прогон не должен менять базу")

    def test_offline_binds_photo_from_manifest(self):
        dish = self._dish("Американо")
        self._write_manifest({"Американо": "dish_americano.jpg"})

        call_command("fetch_dish_photos", "--all", "--offline", stdout=StringIO())

        dish.refresh_from_db()
        self.assertTrue(dish.image, "фотография должна привязаться к блюду")
        self.assertTrue(
            (self.media / dish.image.name).exists(),
            "файл, на который ссылается база, должен лежать на диске",
        )

    def test_offline_gives_placeholder_when_not_in_manifest(self):
        """Блюда нет в манифесте — команда ставит заглушку, чтобы не было дыры."""
        dish = self._dish("Блюдо без фото")
        self._write_manifest({"Другое блюдо": "dish_other.jpg"})

        call_command("fetch_dish_photos", "--all", "--offline", stdout=StringIO())

        dish.refresh_from_db()
        self.assertTrue(dish.image, "без картинки блюдо оставаться не должно")
        self.assertTrue((self.media / dish.image.name).exists())

    def test_offline_handles_broken_manifest(self):
        """Битый JSON в манифесте не должен ронять команду."""
        self._dish()
        (self.media / "dishes" / "photos.json").write_text("{ это не json", encoding="utf-8")
        call_command("fetch_dish_photos", "--offline", stdout=StringIO())

    def test_single_dish_flag_processes_only_it(self):
        first = self._dish("Американо")
        second = self._dish("Капучино")
        self._write_manifest({"Американо": "dish_americano.jpg", "Капучино": "dish_cappuccino.jpg"})

        call_command("fetch_dish_photos", "--offline", "--dish", "Американо", stdout=StringIO())

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertTrue(first.image)
        self.assertFalse(second.image, "второе блюдо трогать не должны")

    def test_missing_file_on_disk_gets_placeholder(self):
        """Файл есть в манифесте, но его нет на диске — блюдо не должно остаться без картинки."""
        dish = self._dish("Американо")
        (self.media / "dishes").mkdir(parents=True, exist_ok=True)
        (self.media / "dishes" / "photos.json").write_text(
            json.dumps({"Американо": {"file": "dish_americano.jpg"}}, ensure_ascii=False),
            encoding="utf-8",
        )

        call_command("fetch_dish_photos", "--all", "--offline", stdout=StringIO())

        dish.refresh_from_db()
        self.assertTrue(dish.image)
        self.assertTrue((self.media / dish.image.name).exists())

    def test_offline_mode_does_not_download_photos(self):
        """В офлайн-режиме фотографии из сети не качаются.

        Один запрос к Wikimedia всё же возможен — команда проверяет SSL-сертификат,
        прежде чем идти в сеть. Поэтому смотрим именно на загрузку файлов.
        """
        self._dish("Американо")
        self._write_manifest({"Американо": "dish_americano.jpg"})

        calls = []
        real_urlopen = mock.patch("urllib.request.urlopen")

        with real_urlopen as fake:
            fake.side_effect = lambda url, *a, **k: calls.append(str(url)) or mock.MagicMock()
            call_command("fetch_dish_photos", "--all", "--offline", stdout=StringIO())

        downloads = [u for u in calls if "upload.wikimedia" in u or "Special:FilePath" in u]
        self.assertEqual(downloads, [], "в офлайн-режиме файлы качать нельзя")


class RefetchPhotosTests(TestCase):
    """Команда refetch_photos."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.media = self.tmp / "media"
        (self.media / "dishes").mkdir(parents=True, exist_ok=True)
        self.override = override_settings(MEDIA_ROOT=str(self.media))
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_runs_without_dishes(self):
        call_command("refetch_photos", stdout=StringIO())

    def test_all_flag_does_not_crash_without_network(self):
        """Без сети команда должна корректно отработать, а не упасть трейсбеком."""
        category = Category.objects.create(name="Категория")
        Dish.objects.create(name="Блюдо", description="о", price=10, category=category)
        with mock.patch("urllib.request.urlopen", side_effect=OSError("сети нет")):
            call_command("refetch_photos", "--all", stdout=StringIO())
