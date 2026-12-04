import json
import os
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from itertools import count
from pathlib import Path

from .terrain import ExportError


_UNCHECKED = object()


def file_state(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def write_json(path, document, progress):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        chunks = []
        encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, indent=2)
        for chunk in encoder.iterencode(document):
            chunks.append(chunk)
            if len(chunks) >= 2048:
                stream.write("".join(chunks))
                chunks.clear()
                progress.check()
        stream.write("".join(chunks))
        stream.write("\n")


def direct_path(path):
    if path.resolve() != path:
        raise ExportError(f"出力の保護のため、リンク先を経由するパスは使用できません。\n{path}")
    return path


def _publish(source, target):
    if os.name == "nt":
        source.rename(target)
    else:
        os.link(source, target, follow_symlinks=False)


def _publish_directory(source, target, replace_empty):
    if os.name == "nt":
        if not replace_empty:
            source.rename(target)
            return
        # Windows directory rename requires an absent destination. rmdir refuses
        # the replacement if a file has appeared in the selected folder.
        target.rmdir()
        try:
            source.rename(target)
        except OSError:
            target.mkdir(exist_ok=True)
            raise
        return
    if replace_empty:
        source.rename(target)
        return
    target.mkdir()
    try:
        source.rename(target)
    except OSError:
        with suppress(OSError):
            target.rmdir()
        raise


def _backup_folder(parent):
    direct_path(parent).mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    for sequence in count():
        suffix = f"_{sequence}" if sequence else ""
        folder = parent / f"{timestamp}{suffix}"
        try:
            folder.mkdir()
        except FileExistsError:
            continue
        return folder


@dataclass
class Output:
    staged: Path | None
    target: Path
    backup: bool = False
    expected: object = _UNCHECKED


def commit_outputs(outputs, progress, mod_parent, backups, guard, new_pack=None):
    progress.check(force=True)
    guard()
    for output in outputs:
        current = file_state(direct_path(output.target))
        if output.expected is not _UNCHECKED and output.expected != current:
            raise ExportError(f"処理中に {output.target} が変更されました。")
        if current is not None and (not output.backup or not output.target.is_file()):
            raise ExportError(f"既存の {output.target} を保護するため、出力を中止しました。")

    changes = []
    backup_root = None
    backup_folders = set()
    try:
        for output in outputs:
            target = direct_path(output.target)
            current = file_state(target)
            if output.expected is not _UNCHECKED and current != output.expected:
                raise ExportError(f"処理中に {target} が変更されました。")
            if current is not None and output.backup:
                if not target.is_file():
                    raise ExportError(f"{target} はバックアップ可能なファイルではありません。")
                try:
                    if backup_root is None:
                        backup_root = _backup_folder(backups)
                        backup_folders.add(backup_root)
                    backup = backup_root / target.relative_to(mod_parent)
                    for folder in backup.parents:
                        if folder == backup_root:
                            break
                        backup_folders.add(folder)
                    direct_path(backup.parent).mkdir(parents=True, exist_ok=True)
                    target.rename(backup)
                except OSError as error:
                    raise ExportError(f"{target} をバックアップに改名できません。\n{error}") from error
            else:
                backup = None
            changes.append((target, backup, None))
            if output.staged is not None:
                target.parent.mkdir(parents=True, exist_ok=True)
                state = file_state(output.staged)
                _publish(output.staged, target)
                changes[-1] = target, backup, state
        if new_pack is not None:
            staged, target, replace_empty = new_pack
            guard()
            _publish_directory(staged, direct_path(target), replace_empty)
    except (OSError, ExportError) as error:
        failed = []
        for target, backup, published in reversed(changes):
            try:
                current = file_state(target)
                if published is not None and current == published:
                    target.unlink()
                elif published is not None and current is not None:
                    raise OSError("出力先が別の処理で変更されました。")
                if backup is not None:
                    _publish(backup, target)
                    if os.name != "nt":
                        with suppress(OSError):
                            backup.unlink()
            except OSError as restore_error:
                remaining = f" 元のファイルは {backup} にあります。" if backup else ""
                failed.append(f"{target} を復元できません。{remaining}\n{restore_error}")
        for folder in sorted(backup_folders, key=lambda path: len(path.parts), reverse=True):
            with suppress(OSError):
                folder.rmdir()
        detail = "\n" + "\n".join(failed) if failed else ""
        raise ExportError(f"ファイルの配置を中止しました。\n{error}{detail}") from error
    return backup_root
