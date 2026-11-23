"""Контракт задачи бенчмарка: `bench/tasks/<id>/task.yaml`.

Проверяются обязательные поля, допустимая категория, совпадение `id`
с именем каталога, наличие фаз и файлов `generate.py` / `validate.py`
(см. `specs/bench-taskset/spec.md`, «Контракт задачи»).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .config import CATEGORIES, PROFILES, load_yaml

REQUIRED_FIELDS = ("id", "title", "category", "seed", "phases", "profile")


class TaskError(ValueError):
    """Некорректный контракт задачи. Текст содержит имя задачи и поле."""


@dataclass
class Task:
    id: str
    title: str
    category: str
    seed: int
    phases: list[dict]
    profile: str
    services: list[str] = field(default_factory=list)
    protected: list[str] = field(default_factory=list)
    fake: dict = field(default_factory=dict)
    path: Path | None = None

    def fake_files(self) -> dict[str, str]:
        """Файлы, которые создаёт `fake`-адаптер (детерминированный ответ)."""
        files = self.fake.get("files") or {}
        if not isinstance(files, dict):
            raise TaskError(f"{self.id}: fake.files должен быть словарём путь→содержимое")
        return {str(name): str(value) for name, value in files.items()}

    def prompt(self, phase: dict | None = None) -> str:
        phase = phase or self.phases[0]
        assert self.path is not None
        return (self.path / str(phase["prompt"])).read_text(encoding="utf-8")

    def generate_path(self) -> Path:
        assert self.path is not None
        return self.path / "generate.py"

    def validate_path(self) -> Path:
        assert self.path is not None
        return self.path / "validate.py"


def load_task(task_dir: Path | str) -> Task:
    task_dir = Path(task_dir)
    name = task_dir.name
    yaml_path = task_dir / "task.yaml"
    if not yaml_path.is_file():
        raise TaskError(f"{name}: отсутствует task.yaml")
    try:
        data = load_yaml(yaml_path)
    except Exception as exc:  # noqa: BLE001 - сообщаем имя задачи и причину
        raise TaskError(f"{name}: не читается task.yaml ({exc})") from exc

    missing = [key for key in REQUIRED_FIELDS if data.get(key) in (None, "", [])]
    if missing:
        raise TaskError(f"{name}: отсутствуют обязательные поля: {', '.join(missing)}")

    category = str(data["category"])
    if category not in CATEGORIES:
        raise TaskError(
            f"{name}: category={category!r} вне допустимых {', '.join(CATEGORIES)}"
        )

    if str(data["id"]) != name:
        raise TaskError(f"{name}: id={data['id']!r} не совпадает с именем каталога")

    seed = data["seed"]
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise TaskError(f"{name}: seed должен быть целым числом")

    profile = str(data["profile"])
    if profile not in PROFILES:
        raise TaskError(
            f"{name}: profile={profile!r} вне допустимых {', '.join(PROFILES)}"
        )

    phases = data["phases"]
    if not isinstance(phases, list) or not phases:
        raise TaskError(f"{name}: phases должен быть непустым списком")
    for index, phase in enumerate(phases):
        if not isinstance(phase, dict) or "id" not in phase or "prompt" not in phase:
            raise TaskError(f"{name}: phases[{index}] должен содержать id и prompt")
        prompt_file = task_dir / str(phase["prompt"])
        if not prompt_file.is_file():
            raise TaskError(
                f"{name}: phases[{index}].prompt={phase['prompt']!r} — файл не найден"
            )

    for required_file in ("generate.py", "validate.py"):
        if not (task_dir / required_file).is_file():
            raise TaskError(f"{name}: отсутствует {required_file}")

    services = [str(item) for item in (data.get("services") or [])]
    protected = [str(item) for item in (data.get("protected") or [])]
    fake = data.get("fake") or {}

    return Task(
        id=name,
        title=str(data["title"]),
        category=category,
        seed=seed,
        phases=[dict(phase) for phase in phases],
        profile=profile,
        services=services,
        protected=protected,
        fake=dict(fake) if isinstance(fake, dict) else {},
        path=task_dir,
    )


def load_tasks(tasks_dir: Path | str) -> tuple[list[Task], list[str]]:
    """Загрузить все задачи каталога. Возвращает (задачи, ошибки)."""
    tasks_dir = Path(tasks_dir)
    tasks: list[Task] = []
    errors: list[str] = []
    if not tasks_dir.is_dir():
        return tasks, [f"каталог задач не найден: {tasks_dir}"]
    for child in sorted(tasks_dir.iterdir()):
        if not child.is_dir() or child.name.startswith((".", "_")):
            continue
        try:
            tasks.append(load_task(child))
        except TaskError as exc:
            errors.append(str(exc))
    return tasks, errors
