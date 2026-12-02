"""Run the vehicle simulator and the ingest worker on one in-process queue.

    uv run --env-file .env python -m workers.pipeline
    uv run --env-file .env python -m workers.pipeline --stop veh-09
    uv run --env-file .env python -m workers.pipeline --replay-duplicates 20

The audio detector runs alongside them, classifying the sound clips the
vehicles upload. Ctrl-C sends a disconnect for every running vehicle, waits
for the worker to store everything queued, then exits.
"""

import argparse
import asyncio
import logging
import os
import signal
from pathlib import Path

from sqlalchemy.ext.asyncio import create_async_engine

from avdata import mongo as avmongo
from workers.detection import AudioDetector
from workers.devices import SensorAgent
from workers.downlink import CommandDownlink
from workers.ingest import IngestWorker
from workers.queue import InProcessQueue
from workers.seed import DEMO_FLEET
from workers.simulator import Simulator

logger = logging.getLogger("workers.pipeline")
STATS_INTERVAL_S = 10


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--run-id", default="run-demo")
    parser.add_argument("--stop", metavar="VEHICLE_ID", help="vehicle that goes silent")
    parser.add_argument(
        "--stop-after",
        type=float,
        default=20.0,
        metavar="SECONDS",
        help="when --stop takes effect (default 20)",
    )
    parser.add_argument(
        "--replay-duplicates",
        type=int,
        default=0,
        metavar="N",
        help="resend the last N messages once, to show they are stored only once",
    )
    parser.add_argument(
        "--replay-after",
        type=float,
        default=15.0,
        metavar="SECONDS",
        help="when the replay happens (default 15)",
    )
    return parser.parse_args()


def require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"{name} is not set. Run with: uv run --env-file .env ...")
    return value


async def log_stats(worker: IngestWorker, detector: AudioDetector | None) -> None:
    while True:
        await asyncio.sleep(STATS_INTERVAL_S)
        logger.info("Ingest totals: %s", dict(sorted(worker.stats.items())))
        if detector and detector.stats:
            logger.info("Audio detections: %s", dict(sorted(detector.stats.items())))


def start_detector(mongo_db, media_dir: Path) -> AudioDetector | None:
    """The audio detector, or None if its model can't be loaded. The rest of the
    pipeline runs either way."""
    try:
        detector = AudioDetector(mongo_db, media_dir, list(DEMO_FLEET))
    except (OSError, ValueError, KeyError) as error:
        logger.warning("Audio detector not started: %s", error)
        return None
    metrics = detector.model.metrics
    logger.info(
        "Audio detector: model %s, %.1f%% accurate on %d held-out %s clips",
        detector.model.version,
        100 * metrics["test_accuracy"],
        metrics["test_clips"],
        metrics["dataset"],
    )
    return detector


async def monitor_connectivity(worker: IngestWorker, tenant_ids: list[str]) -> None:
    """Raise and clear disconnect alerts every STATS_INTERVAL_S.

    The first check waits one interval. At startup every vehicle still looks
    offline from the previous run, until its first heartbeat is stored.
    """
    while True:
        await asyncio.sleep(STATS_INTERVAL_S)
        try:
            await worker.check_connectivity_alerts(tenant_ids)
        except Exception:
            logger.exception("Connectivity alert check failed")


async def main() -> None:
    args = parse_args()
    engine = create_async_engine(require_env("APP_DATABASE_URL"))
    mongo = avmongo.connect(require_env("MONGO_URL"))
    queue = InProcessQueue()
    mongo_db = mongo[require_env("MONGO_DB")]
    worker = IngestWorker(engine, mongo_db)
    media_dir = Path(os.environ.get("MEDIA_DIR", "media"))
    detector = start_detector(mongo_db, media_dir)
    simulator = Simulator(
        queue,
        run_id=args.run_id,
        stop=args.stop,
        stop_after_s=args.stop_after,
        replay_duplicates=args.replay_duplicates,
        replay_after_s=args.replay_after,
        traffic=True,
        # Vehicles only upload sound clips when something will analyse them.
        media_dir=media_dir if detector else None,
    )

    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stopping.set)

    logger.info(
        "Simulating %d vehicles on run %s. Ctrl-C to stop.",
        len(simulator.vehicles),
        args.run_id,
    )
    worker_task = asyncio.create_task(worker.run(queue))
    stats_task = asyncio.create_task(log_stats(worker, detector))
    connectivity_task = asyncio.create_task(
        monitor_connectivity(worker, list(DEMO_FLEET))
    )
    sim_task = asyncio.create_task(simulator.run())
    downlink = CommandDownlink(engine, simulator, list(DEMO_FLEET))
    downlink_task = asyncio.create_task(downlink.run())
    sensor_task = asyncio.create_task(
        SensorAgent(engine, simulator, list(DEMO_FLEET)).run()
    )
    background = [sim_task, downlink_task, sensor_task, connectivity_task]
    if detector:
        background.append(asyncio.create_task(detector.run()))
    try:
        await stopping.wait()
    finally:
        for task in background:
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        await simulator.disconnect()
        await queue.drain()
        for task in (worker_task, stats_task):
            task.cancel()
        await asyncio.gather(worker_task, stats_task, return_exceptions=True)
        logger.info("Final ingest totals: %s", dict(sorted(worker.stats.items())))
        await engine.dispose()
        await mongo.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s"
    )
    asyncio.run(main())
