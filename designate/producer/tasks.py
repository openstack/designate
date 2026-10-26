# Copyright 2015 Hewlett-Packard Development Company, L.P.
#
# Author: Endre Karlson <endre.karlson@hpe.com>
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.
import abc
import datetime

from oslo_log import log as logging
from oslo_utils import timeutils

from designate.central import rpcapi
from designate.common import constants
import designate.conf
from designate import context
from designate import exceptions
from designate import plugin
from designate import rpc
from designate.worker import rpcapi as worker_rpcapi


CONF = designate.conf.CONF
LOG = logging.getLogger(__name__)


class PeriodicTask(plugin.ExtensionPlugin, metaclass=abc.ABCMeta):
    """Abstract Producer periodic task
    """
    __plugin_ns__ = 'designate.producer_tasks'
    __plugin_type__ = 'producer_task'

    def __init__(self):
        super().__init__()
        self.my_partitions = None

    @abc.abstractmethod
    def __call__(self):
        pass

    @property
    @abc.abstractmethod
    def __plugin_name__(self):
        pass

    @property
    def central_api(self):
        return rpcapi.CentralAPI.get_instance()

    @property
    def worker_api(self):
        return worker_rpcapi.WorkerAPI.get_instance()

    def on_partition_change(self, my_partitions, members, event):
        """Refresh partitions attribute
        """
        self.my_partitions = my_partitions

    def _my_range(self):
        """Returns first and last partitions
        """
        return self.my_partitions[0], self.my_partitions[-1]

    def _filter_between(self, col):
        """Generate BETWEEN filter based on _my_range
        """
        return {col: "BETWEEN %s,%s" % self._my_range()}

    def _iter(self, method, *args, **kwargs):
        kwargs.setdefault("limit", CONF[self.name].per_page)
        while True:
            items = method(*args, **kwargs)

            # Stop fetching if there's no more items
            if len(items) == 0:
                return
            else:
                kwargs["marker"] = items[-1].id

            yield from items

    def _iter_zones(self, ctxt, criterion=None):
        criterion = criterion or {}
        criterion.update(self._filter_between('shard'))
        return self._iter(self.central_api.find_zones, ctxt, criterion)


class DeletedZonePurgeTask(PeriodicTask):
    """Purge deleted zones that are exceeding the grace period time interval.
    Deleted zones have values in the deleted_at column.
    Purging means removing them from the database entirely.
    """
    __plugin_name__ = 'zone_purge'

    def __call__(self):
        """Call the Central API to perform a purge of deleted zones based on
        expiration time and sharding range.
        """
        pstart, pend = self._my_range()
        LOG.info(
            "Performing deleted zone purging for %(start)s to %(end)s",
            {
                "start": pstart,
                "end": pend
            })

        delta = datetime.timedelta(seconds=CONF[self.name].time_threshold)
        time_threshold = timeutils.utcnow() - delta
        LOG.debug("Filtering deleted zones before %s", time_threshold)

        criterion = self._filter_between('shard')
        criterion['deleted'] = '!0'
        criterion['deleted_at'] = "<=%s" % time_threshold

        ctxt = context.DesignateContext.get_admin_context()
        ctxt.all_tenants = True

        self.central_api.purge_zones(
            ctxt,
            criterion,
            limit=CONF[self.name].batch_size,
        )


class PeriodicExistsTask(PeriodicTask):
    __plugin_name__ = 'periodic_exists'

    def __init__(self):
        super().__init__()
        self.notifier = rpc.get_notifier('producer')

    @staticmethod
    def _get_period(seconds):
        interval = datetime.timedelta(seconds=seconds)
        end = timeutils.utcnow()
        return end - interval, end

    def __call__(self):
        pstart, pend = self._my_range()

        LOG.info(
            "Emitting zone exist events for shards %(start)s to %(end)s",
            {
                "start": pstart,
                "end": pend
            })

        ctxt = context.DesignateContext.get_admin_context()
        ctxt.all_tenants = True

        start, end = self._get_period(CONF[self.name].interval)

        extra_data = {
            "audit_period_beginning": start,
            "audit_period_ending": end
        }

        counter = 0

        for zone in self._iter_zones(ctxt):
            counter += 1

            zone_data = zone.to_dict()
            zone_data.update(extra_data)

            self.notifier.info(ctxt, 'dns.domain.exists', zone_data)
            self.notifier.info(ctxt, 'dns.zone.exists', zone_data)

        LOG.info(
            "Finished emitting %(counter)d events for shards "
            "%(start)s to %(end)s",
            {
                "start": pstart,
                "end": pend,
                "counter": counter
            })


class PeriodicSecondaryRefreshTask(PeriodicTask):
    __plugin_name__ = 'periodic_secondary_refresh'

    def __call__(self):
        pstart, pend = self._my_range()
        LOG.info(
            "Refreshing zones for shards %(start)s to %(end)s",
            {
                "start": pstart,
                "end": pend
            })

        ctxt = context.DesignateContext.get_admin_context()
        ctxt.all_tenants = True

        # each zone can have a different refresh / expire etc interval defined
        # in the SOA at the source / master servers
        criterion = {
            "type": "SECONDARY"
        }
        for zone in self._iter_zones(ctxt, criterion):
            # NOTE: If the zone isn't transferred yet, ignore it.
            if zone.transferred_at is None:
                continue

            now = timeutils.utcnow(True)

            transferred = timeutils.parse_isotime(str(zone.transferred_at))
            seconds = timeutils.delta_seconds(transferred, now)
            if seconds > zone.refresh:
                LOG.debug(
                    "Zone %(id)s has %(seconds)d seconds since last transfer, "
                    "executing AXFR",
                    {
                        "id": zone.id,
                        "seconds": seconds
                    }
                )
                self.central_api.xfr_zone(ctxt, zone.id)


class PeriodicGenerateDelayedNotifyTask(PeriodicTask):
    """Generate delayed NOTIFY transactions
    Scan the database for zones with the delayed_notify flag set.
    """
    __plugin_name__ = 'delayed_notify'

    def __call__(self):
        """Fetch a list of zones with the delayed_notify flag set up to
        "batch_size"
        Call Worker to emit NOTIFY transactions,
        Reset the flag.
        """
        ctxt = context.DesignateContext.get_admin_context()
        ctxt.all_tenants = True

        # Select zones where "delayed_notify" is set and starting from the
        # oldest "updated_at".
        # There's an index on delayed_notify.
        criterion = self._filter_between('shard')
        criterion['delayed_notify'] = True
        criterion['increment_serial'] = False
        zones = self.central_api.find_zones(
            ctxt,
            criterion,
            limit=CONF[self.name].batch_size,
            sort_key='updated_at',
            sort_dir='asc',
        )

        for zone in zones:
            if zone.action == 'NONE':
                zone.action = 'UPDATE'
                zone.status = 'PENDING'
            elif zone.action == 'DELETE':
                LOG.debug(
                    'Skipping delayed NOTIFY for %(id)s being DELETED',
                    {
                        'id': zone.id,
                    }
                )
                continue
            self.worker_api.update_zone(ctxt, zone)
            zone.delayed_notify = False
            self.central_api.update_zone(ctxt, zone)
            LOG.debug(
                'Performed delayed NOTIFY for %(id)s',
                {
                    'id': zone.id,
                }
            )


class PeriodicIncrementSerialTask(PeriodicTask):
    __plugin_name__ = 'increment_serial'

    def __call__(self):
        ctxt = context.DesignateContext.get_admin_context()
        ctxt.all_tenants = True

        # Select zones where "increment_serial" is set and starting from the
        # oldest "updated_at".
        # There's an index on increment_serial.
        criterion = self._filter_between('shard')
        criterion['increment_serial'] = True
        zones = self.central_api.find_zones(
            ctxt,
            criterion,
            limit=CONF[self.name].batch_size,
            sort_key='updated_at',
            sort_dir='asc',
        )
        for zone in zones:
            if zone.action == 'DELETE':
                LOG.debug(
                    'Skipping increment serial for %(id)s being DELETED',
                    {
                        'id': zone.id,
                    }
                )
                continue

            serial = self.central_api.increment_zone_serial(ctxt, zone)
            # The zone is passed to Central over RPC, so the producer's
            # object still has the previous serial. Keep it in sync before
            # sending it to Worker.
            zone.serial = serial
            LOG.debug(
                'Incremented serial for %(id)s to %(serial)d',
                {
                    'id': zone.id,
                    'serial': serial,
                }
            )
            if not zone.delayed_notify:
                # Notify the backend.
                if zone.action == 'NONE':
                    zone.action = 'UPDATE'
                    zone.status = 'PENDING'
                self.worker_api.update_zone(ctxt, zone)


class WorkerPeriodicRecovery(PeriodicTask):
    __plugin_name__ = 'worker_periodic_recovery'

    def __call__(self):
        pstart, pend = self._my_range()
        LOG.info(
            "Recovering zones for shards %(start)s to %(end)s",
            {
                "start": pstart,
                "end": pend
            })

        ctxt = context.DesignateContext.get_admin_context()
        ctxt.all_tenants = True

        self.worker_api.recover_shard(ctxt, pstart, pend)


class PeriodicCheckServiceStatusTask(PeriodicTask):
    __plugin_name__ = 'periodic_check_service_status'

    def _iter_service_statuses(self, ctxt, criterion=None):
        criterion = criterion or {}
        return self._iter(self.central_api.find_service_statuses,
                          ctxt, criterion)

    def __call__(self):
        LOG.info("Checking for stale service statuses")

        ctxt = context.DesignateContext.get_admin_context()
        ctxt.all_tenants = True

        # Move service status from "UP" to "DOWN"
        criterion = {"status": constants.SERVICE_UP}
        for service_status in self._iter_service_statuses(ctxt, criterion):
            if not service_status.heartbeated_at:
                continue
            now = timeutils.utcnow()
            seconds = timeutils.delta_seconds(
                service_status.heartbeated_at, now)
            if seconds > CONF[self.name].time_threshold:
                LOG.debug("Service status %(id)s has %(seconds)d seconds "
                          "since last heartbeat, marking 'DOWN'",
                          {"id": service_status.id, "seconds": seconds})
                service_status.status = constants.SERVICE_DOWN
                self.central_api.update_service_status(ctxt, service_status)


class PeriodicCleanupStoppedServiceStatusTask(PeriodicTask):
    __plugin_name__ = 'periodic_cleanup_stopped_service_status'

    def _iter_service_statuses(self, ctxt, criterion=None):
        criterion = criterion or {}
        return self._iter(self.central_api.find_service_statuses,
                          ctxt, criterion)

    def _delete_stale_down_services(self, ctxt):
        time_threshold = CONF[self.name].time_threshold
        if time_threshold <= 0:
            return

        threshold = (timeutils.utcnow() -
                     datetime.timedelta(seconds=time_threshold))
        criterion = {"status": constants.SERVICE_DOWN}
        try:
            for service_status in self._iter_service_statuses(ctxt, criterion):
                if not service_status.heartbeated_at:
                    continue
                if service_status.heartbeated_at < threshold:
                    LOG.debug(
                        "Service status %(id)s has been DOWN since "
                        "%(heartbeated_at)s, deleting",
                        {"id": service_status.id,
                         "heartbeated_at": service_status.heartbeated_at})
                    self.central_api.delete_service_status(
                        ctxt, service_status)
        except exceptions.MarkerNotFound:
            pass

    def __call__(self):
        LOG.info("Cleaning up stopped service statuses")

        ctxt = context.DesignateContext.get_admin_context()
        ctxt.all_tenants = True

        criterion = {"status": constants.SERVICE_STOPPED}
        try:
            for service_status in self._iter_service_statuses(ctxt, criterion):
                self.central_api.delete_service_status(ctxt, service_status)
        except exceptions.MarkerNotFound:
            pass

        self._delete_stale_down_services(ctxt)


class PeriodicStalePtrRecordsRemovalTask(PeriodicTask):
    """Remove PTR records that point to non-existing floating IPs.
    """
    __plugin_name__ = 'stale_ptr_removal'

    def _get_existing_floating_ip_ids(self, ctxt):
        """Fetch existing floating IP IDs from neutron.

        Returns:
            set: Set of existing floating IP IDs, or None if fetch failed
        """
        try:
            fips = self.central_api.get_floating_ips(
                ctxt, region=CONF.neutron.region_name)
            return {fip['id'] for fip in fips}
        except Exception as e:
            LOG.warning("Failed to get floating IPs from neutron: %s", e)
            return None

    def _identify_stale_ptr_records(self, ptr_records, existing_fip_ids):
        """Identify PTR records that point to non-existing floating IPs.

        Args:
            ptr_records: List of PTR records to check
            existing_fip_ids: Set of existing floating IP IDs

        Returns:
            list: List of stale PTR records
        """
        stale_ptr_records = []
        for ptr_record in ptr_records:
            if ptr_record.managed_resource_region != CONF.neutron.region_name:
                continue

            fip_id = ptr_record.managed_resource_id

            if fip_id not in existing_fip_ids:
                LOG.debug("PTR record %s is stale - FIP %s no longer "
                         "exists in neutron",
                         ptr_record.id, fip_id)
                stale_ptr_records.append(ptr_record)

        return stale_ptr_records

    def _delete_ptr_record(self, context_elevated, ptr_record):
        """Delete a single PTR record.

        Args:
            context_elevated: Elevated designate context
            ptr_record: PTR record to delete

        Returns:
            bool: True if deletion succeeded, False otherwise
        """
        try:
            LOG.info('Deleting stale PTR record %s for FIP %s',
                    ptr_record.id, ptr_record.managed_resource_id)

            self.central_api.delete_managed_records(
                context_elevated, zone_id=ptr_record.zone_id,
                criterion={'id': ptr_record.id})

            LOG.info('Successfully deleted PTR record %s',
                    ptr_record.id)
            return True

        except Exception as e:
            LOG.error("Failed to delete PTR record %s: %s",
                     ptr_record.id, e)
            return False

    def _process_stale_records(self, ctxt, stale_ptr_records):
        """Process and delete stale PTR records.

        Args:
            ctxt: Designate context
            stale_ptr_records: List of stale PTR records to delete

        Returns:
            int: Number of successfully deleted records
        """
        context_elevated = ctxt.elevated(
            all_tenants=True, edit_managed_records=True)
        deleted_count = 0

        for ptr_record in stale_ptr_records:
            if self._delete_ptr_record(context_elevated, ptr_record):
                deleted_count += 1

        LOG.info('Successfully cleaned up %d out of %d stale '
                 'PTR records',
                 deleted_count, len(stale_ptr_records))
        return deleted_count

    def _iter_ptr_records(self, ctxt):
        criterion = self._filter_between('zone_shard')
        criterion['managed_resource_region'] = CONF.neutron.region_name
        return self._iter(self.central_api.get_ptr_records, ctxt, criterion)

    def __call__(self):
        if not CONF.neutron.region_name:
            LOG.warning('Neutron region_name is not configured; skipping '
                        'stale PTR record cleanup')
            return

        pstart, pend = self._my_range()
        LOG.info(
            "Fetching and removing stale PTR records for shards "
            "%(start)s to %(end)s",
            {
                "start": pstart,
                "end": pend
            })

        try:
            ctxt = context.DesignateContext.get_admin_context()
            ptr_records = list(self._iter_ptr_records(ctxt))

            # Early return if no PTR records to process
            if not ptr_records:
                return

            # Get existing floating IP IDs from neutron
            existing_fip_ids = self._get_existing_floating_ip_ids(ctxt)

            # Treat a fetch failure the same as an empty result: neither
            # tells us floating IPs genuinely don't exist, and proceeding
            # would mark every PTR record in the shard as stale.
            if not existing_fip_ids:
                LOG.warning(
                    "No existing floating IPs were returned from "
                    "neutron; skipping stale PTR record cleanup for "
                    "shards %(start)s to %(end)s this cycle as a "
                    "safety measure against mass deletion.",
                    {"start": pstart, "end": pend})
                return

            # Identify stale PTR records
            stale_ptr_records = self._identify_stale_ptr_records(
                ptr_records, existing_fip_ids)

            # Process deletions if there are stale records
            if stale_ptr_records:
                self._process_stale_records(ctxt, stale_ptr_records)

        except Exception as e:
            LOG.error("Error during stale PTR record processing: %s", e)
