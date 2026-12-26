"""Install the Simple PM skill files and keep a rollback receipt."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import sys
from uuid import uuid4


SOURCE = Path(__file__).resolve().parents[1] / "skills"
DEFAULT = Path.home() / ".agents" / "skills"


def occupied(path):
    return path.exists() or path.is_symlink()


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def directory_identity(directory):
    physical = directory.resolve(strict=True)
    info = physical.stat()
    if not info.st_ino:
        raise ValueError(f"Не удалось определить идентификатор каталога: {directory}")
    return {"path": str(physical), "device": info.st_dev, "inode": info.st_ino}


def install(source, destination, preview):
    source_files = sorted(source.glob("*/SKILL.md"))
    if not source_files:
        raise ValueError("Нет навыков для установки")
    if any(not re.fullmatch(r"[a-z0-9-]+", file.parent.name) or file.is_symlink()
           or file.parent.is_symlink() for file in source_files):
        raise ValueError("Некорректный каталог навыка")
    names = [file.parent.name for file in source_files]
    conflicts = [name for name in names if occupied(destination / name)]
    if preview:
        return {"destination": str(destination), "skills": names, "conflicts": conflicts}
    if conflicts:
        raise ValueError("Уже существуют: " + ", ".join(conflicts))
    destination.mkdir(parents=True, exist_ok=True)
    root = directory_identity(destination)
    receipt = destination.parent / f".simple-pm-install-{uuid4().hex}.json"
    created = {}
    try:
        for file in source_files:
            target_dir = destination / file.parent.name
            target_dir.mkdir()
            created[target_dir.name] = directory_identity(target_dir)
            shutil.copyfile(file, target_dir / file.name)
        record = {
            "destination": str(destination),
            "root": root,
            "directories": created,
            "skills": {name: digest(destination / name / "SKILL.md") for name in created},
        }
        with receipt.open("x", encoding="utf-8") as handle:
            json.dump(record, handle)
    except Exception:
        for name in reversed(created):
            directory = destination / name
            if directory_identity(destination) != root or directory_identity(directory) != created[name]:
                continue
            (directory / "SKILL.md").unlink(missing_ok=True)
            directory.rmdir()
        raise
    return {"skills": names, "rollback_receipt": str(receipt)}


def rollback(receipt, destination):
    record = json.loads(receipt.read_text(encoding="utf-8"))
    if Path(record["destination"]) != destination or not record["skills"]:
        raise ValueError("Квитанция относится к другому каталогу")
    if "root" not in record or "directories" not in record:
        raise ValueError("Старая квитанция без идентификаторов каталогов. Требуется ручной откат.")
    if directory_identity(destination) != record["root"]:
        raise ValueError("Каталог установки заменён или перенаправлен")
    paths = []
    for name, expected in record["skills"].items():
        if not re.fullmatch(r"[a-z0-9-]+", name):
            raise ValueError("Некорректное имя в квитанции")
        directory = destination / name
        file = directory / "SKILL.md"
        if not occupied(directory):
            continue
        if (directory.is_symlink() or directory_identity(directory) != record["directories"][name]
                or file.is_symlink() or not file.is_file()
                or list(directory.iterdir()) != [file] or digest(file) != expected):
            raise ValueError(f"Навык изменён после установки: {name}")
        paths.append(file)
    for file in paths:
        file.unlink()
        file.parent.rmdir()
    receipt.unlink()
    return {"removed": [file.parent.name for file in paths]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["preview", "install", "rollback"])
    parser.add_argument("--destination", type=Path, default=DEFAULT)
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args()
    destination = args.destination.absolute()
    try:
        if args.mode == "rollback":
            if args.receipt is None:
                parser.error("Укажите --receipt")
            result = rollback(args.receipt, destination)
        else:
            result = install(SOURCE, destination, preview=args.mode == "preview")
        print(json.dumps(result, ensure_ascii=True))
    except (OSError, ValueError, KeyError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
