import asyncio
from pathlib import Path

from english_bot.domain import UserError


async def run_process(*args: str, timeout: float = 20, stdin: bytes | None = None) -> bytes:  # noqa: ASYNC109
    """No shell, bounded runtime, killed and reaped even on cancellation."""
    process = None
    try:
        async with asyncio.timeout(timeout):
            process = await asyncio.create_subprocess_exec(
                *map(str, args),
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            output, _ = await process.communicate(stdin)
            if process.returncode:
                raise UserError("Не удалось обработать медиафайл. Попробуйте позже.")
            return output
    except FileNotFoundError:
        raise UserError(
            "Обработка медиа не настроена: требуется FFmpeg и локальная модель голоса."
        ) from None
    except TimeoutError:
        raise UserError("Обработка медиа заняла слишком много времени. Попробуйте позже.") from None
    finally:
        if process and process.returncode is None:
            process.kill()
            await process.wait()


def inside(root: Path, path: Path) -> Path:
    root, path = root.resolve(), path.resolve()
    if not path.is_relative_to(root):
        raise UserError("Медиафайл недоступен.")
    return path
