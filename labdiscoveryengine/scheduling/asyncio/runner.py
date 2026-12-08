import signal
import asyncio
import logging

import redis.exceptions

from typing import Dict

logger = logging.getLogger(__name__)

from labdiscoveryengine.scheduling.asyncio.resource_worker import ResourceWorker, initialize_worker
from labdiscoveryengine.scheduling.asyncio.healthcheck_worker import ResourceHealthchecksWorker
from labdiscoveryengine.scheduling.asyncio import redis as scheduler_redis
from labdiscoveryengine.scheduling.asyncio.redis import aioredis_store, async_lua_scripts, reapply_maintenance

from labdiscoveryengine.utils import lde_config
import time

class WorkerAggregator:
    def __init__(self):
        self.resource_workers: Dict[str, ResourceWorker] = {
            # resource: task
        }
        self.healthcheck_workers: Dict[str, ResourceHealthchecksWorker] = {
            # resource: task
        }
        self.stopping = False
        self.stopped = True
        self.task = None

    async def run(self):
        """
        Run adding new workers if needed or removing the ones that are not present anymore
        """
        self.stopped = False
        try:
            while not self.stopping:
                try:
                    await self.step()
                except (redis.exceptions.ConnectionError, redis.exceptions.BusyLoadingError) as err:
                    logger.warning("Reservation Redis unavailable (%s); retrying", err)
                except Exception:
                    # Resources stay withdrawn until a step completes for this generation.
                    logger.error("Scheduler step failed; retrying", exc_info=True)
                await asyncio.sleep(1)

        except asyncio.CancelledError:
            pass

        finally:
            logger.info("Stopping every worker...")

            for resource in list(self.resource_workers):
                await self.resource_workers[resource].stop()
            for resource in list(self.healthcheck_workers):
                await self.healthcheck_workers[resource].stop()

            self.stopped = True

    async def follow_generation(self):
        """Every Redis start is a new generation: retire old work before any resource reopens."""
        run_id = (await aioredis_store.info('server'))['run_id']
        if run_id == scheduler_redis.current_generation:
            return
        if scheduler_redis.current_generation:
            logger.error("Reservation Redis restarted (generation %s, previously %s). Interrupted sessions and "
                         "queues end; each resource reopens when its laboratory confirms it is free.",
                         run_id, scheduler_redis.current_generation)
        # Cancelling closes the old processors' laboratory requests.
        for worker in self.resource_workers.values():
            await worker.stop()
        await reapply_maintenance()
        scheduler_redis.current_generation = run_id

    async def step(self):
        await self.follow_generation()
        for resource in lde_config.resources:
            if resource not in self.resource_workers:
                self.resource_workers[resource] = ResourceWorker(resource)
                await self.resource_workers[resource].start()
                self.healthcheck_workers[resource] = ResourceHealthchecksWorker(resource)
                await self.healthcheck_workers[resource].start()
            
            elif not self.resource_workers[resource].running() and not self.stopping:
                logger.info(f"Resource {resource} was stopped. Restarting it...")
                await self.resource_workers[resource].start()
            if not self.healthcheck_workers[resource].task or self.healthcheck_workers[resource].task.done():
                await self.healthcheck_workers[resource].start()

        for resource in list(self.resource_workers):
            if resource not in lde_config.resources:
                await self.resource_workers[resource].stop()
                await self.healthcheck_workers[resource].stop()
                del self.resource_workers[resource]
                del self.healthcheck_workers[resource]

        await async_lua_scripts.expire_idle_reservations()

    def start(self):
        self.task = asyncio.create_task(self.run())
        return self.task

    def stop(self):
        self.stopping = True
        self.task.cancel()

aggregator = WorkerAggregator()

async def main():
    """
    """
    asyncio.get_event_loop().add_signal_handler(signal.SIGINT, lambda : signal_handler(signal.SIGINT))
    asyncio.get_event_loop().add_signal_handler(signal.SIGTERM, lambda : signal_handler(signal.SIGTERM))

    logger.info("WorkerAggregator running forever...")

    await initialize_worker()

    global aggregator
    await aggregator.start()

    logger.info(f"WorkerAggregator stopped...")

def signal_handler(signal):
    logger.info(f"Received signal {signal}, requesting stop")
    aggregator.stop()
