"""
proxy.py — entry point of the backup proxy container.

Runs on the HyperCore Manager VM (self-proxy) or in a small VM per remote cluster. It reads
hot-added snapshot clones, writes qcow2 chains onto backup targets, flattens points for restores
and verifies chains. It never talks to HyperCore and never keeps cluster credentials.
"""
from __future__ import annotations

import logging
import os
import signal
import threading
import time

import api
import config
import hostcfg
import images
import jobs
import keystore
import log
import mounts as mounts_mod
import targets
import tls


def main() -> None:
    cfg = config.load()
    os.makedirs(cfg.data_dir, exist_ok=True)
    log.configure(level=os.getenv('PROXY_LOG_LEVEL', 'INFO'), log_dir=os.path.join(cfg.data_dir, 'logs'))
    logger = logging.getLogger('proxy.main')
    if not cfg.api_token:
        logger.warning('PROXY_API_TOKEN is not set; REST API authentication is disabled')
    before, after = hostcfg.quiet_kernel_console()
    if before is not None and before != after:
        logger.info('kernel console log level lowered', extra={'printk_before': before, 'printk_after': after})
    backend = images.make_backend(cfg.backend, cfg.nbd_slots, cfg.dev_dir, lazy_refcounts=cfg.qcow2_lazy_refcounts, cache=cfg.nbd_cache)
    mounter = targets.Mounter(cfg.data_dir)
    engine = jobs.Engine(cfg, backend, mounter)
    keys = keystore.KeyStore(cfg.data_dir, enabled=cfg.keystore)
    mounts = mounts_mod.MountManager(cfg, backend, mounter, keystore=keys)
    # A previous container life may have been stopped while images were attached or a point was
    # mounted; the kernel keeps such nbd/dm/loop devices and they refuse I/O until cleared.
    if hasattr(backend, 'reset_all'):
        logger.info('nbd slots reset', extra={'disconnected': backend.reset_all(), 'slots': cfg.nbd_slots})
    try:
        logger.info('leftover mounts cleaned', extra=mounts.cleanup_leftovers())
    except Exception:                               # noqa: BLE001
        logger.exception('leftover cleanup failed')
    try:
        import identity
        identity.SELFCHECK.update(backend.selfcheck(os.path.join(cfg.data_dir, 'selfcheck-start')))
        logger.info('self-check passed', extra=identity.SELFCHECK)
    except Exception as e:                          # noqa: BLE001 — reported through /identity, jobs re-check
        import identity
        identity.SELFCHECK.update({'ok': False, 'error': str(e)})
        logger.error('self-check FAILED: %s', e)
    ssl_ctx, fp = tls.context_for(cfg)
    app = api.create_app(cfg, engine, mounts, tls_fingerprint=fp, keystore=keys)

    def _idle_sweeper():
        while True:
            time.sleep(60)
            try:
                mounts.sweep_idle()
            except Exception:                       # noqa: BLE001
                logging.getLogger('proxy.mounts').exception('idle sweep failed')
    threading.Thread(target=_idle_sweeper, name='flr-idle', daemon=True).start()
    logger.info('Proxy starting', extra={'api_port': cfg.api_port, 'backend': backend.name, 'nbd_slots': cfg.nbd_slots, 'options': getattr(backend, 'options', {}),
                                         'data_dir': cfg.data_dir, 'tls': cfg.tls, 'tls_fingerprint': fp})
    api.start(app, cfg.api_port, ssl_ctx)

    stop = threading.Event()

    def _handle(signum, _frame):
        logger.info('Shutdown signal received', extra={'signal': signum})
        stop.set()

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)
    stop.wait()
    mounts.unmount_all()
    logger.info('Proxy stopped')


if __name__ == '__main__':
    main()
