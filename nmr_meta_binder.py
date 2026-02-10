import contextlib
import csv
import datetime
import logging
import os

import irods.exception
import irods.path

import nmr_parser


SYSTEM_NMR_META = 'sysmdt_nmr_meta_extractor'
SYSTEM_NMR_META_VERSION = 'sysmdt_nmr_meta_version'


class NMR_meta_binder():

    def __init__(self, path_to_local_folder, path_to_rdms_folder, path_to_csv_file,
                 max_depth, irods_connector, zipped=False, single_experiment=False):
        self.path_to_local_folder = os.path.expanduser(path_to_local_folder)
        self.path_to_rdms_folder = path_to_rdms_folder
        self.irods_connector = irods_connector
        self.path_to_csv_file = path_to_csv_file
        self.max_depth = max_depth
        self.zipped = zipped
        self.single_experiment = single_experiment

        # === NEW: Pre-query for existing metadata ===
        self.existing_metadata_paths = set()
        if not self.single_experiment:  # skip in single mode (not worth it)
            try:
                self.existing_metadata_paths = self.irods_connector.get_paths_with_nmr_metadata(
                    self.path_to_rdms_folder
                )
            except Exception as e:
                logging.warning(f"Pre-query failed: {e}. Will fall back to per-item checks.")

        logging.debug(f'path_to_local_folder : {path_to_local_folder}')
        logging.debug(f'path_to_rdms_folder  : {path_to_rdms_folder}')
        logging.debug(f'path_to_csv_file     : {path_to_csv_file}')
        logging.debug(f'zipped mode          : {zipped}')
        logging.debug(f'single_experiment    : {single_experiment}')
        logging.debug(f'Pre-fetched existing metadata paths: {len(self.existing_metadata_paths):,}')

        self.all_metadata = []
        self.keys = []

    def execute(self):
        if self.single_experiment:
            if not nmr_parser.is_experiment(self.path_to_local_folder):
                logging.error(f"The provided local path is not an NMR experiment folder: {self.path_to_local_folder}")
                return
            logging.info(f'Processing single experiment: {self.path_to_local_folder}')
            self.bind_metadata(self.path_to_local_folder)
        else:
            if not self.irods_connector.collection_exists(self.path_to_rdms_folder):
                logging.warning(f'Irods collection {self.path_to_rdms_folder} does not exist!')
            else:
                self.scan_directory_and_subfolders(self.path_to_local_folder, depth=0)
        self.print_csv_if_needed()

    def scan_directory_and_subfolders(self, current_path, depth):
        try:
            if nmr_parser.is_experiment(current_path):
                logging.info(f'{current_path} : attempting to bind metadata')
                self.bind_metadata(current_path)
            elif depth < self.max_depth:
                current_folder_on_irods = self._get_path_on_irods_server(current_path)
                if not self.irods_connector.collection_exists(current_folder_on_irods):
                    logging.info(f'Skipping {current_path}. Corresponding RDMS folder does not exist!')
                    return

                logging.info(f'{current_path} : scanning subfolders')
                next_level_subfolders = get_subdirectories(current_path)
                for next_level_dir in next_level_subfolders:
                    self.scan_directory_and_subfolders(next_level_dir, depth+1)
            else:
                logging.debug(f'{current_path}: max depth reached.')

        except Exception as e:
            logging.debug(f'{current_path} : exception occurred analyzing current_path {e}')

    def bind_metadata(self, experiment_folder):
        experiment_folder_on_irods = self._get_path_on_irods_server(experiment_folder)
        irods_path_str = str(experiment_folder_on_irods)

        # === Early skip using pre-query ===
        if irods_path_str in self.existing_metadata_paths:
            logging.debug(f"Pre-query skip: {experiment_folder} already has metadata")
            return

        item_type = "data object" if self.zipped else "collection"
        logging.info(f'Analyzing `{experiment_folder}`')
        logging.info(f'\t Corresponding iRODS {item_type}: `{experiment_folder_on_irods}`')

        try:
            if self.zipped:
                irods_item = self.irods_connector.get_dataobject(experiment_folder_on_irods)
            else:
                irods_item = self.irods_connector.get_collection(experiment_folder_on_irods)
        except (irods.exception.CollectionDoesNotExist,
                irods.exception.DataObjectDoesNotExist):
            logging.warning(f'\t\t iRODS {item_type} does not exist `{experiment_folder_on_irods}`')
            return

        # Fallback check (in case pre-query missed something)
        if irods_item.metadata.get_all(SYSTEM_NMR_META):
            logging.warning(f'\t\tiRODS {item_type} `{experiment_folder_on_irods}` already has nmr metadata')
            return

        metadata = nmr_parser.parse(experiment_folder)
        if not metadata:
            logging.warning(f'\t\tCannot extract metadata for experiment `{experiment_folder}`')
            return

        prepared_metadata = self._prepare_metadata(metadata, experiment_folder_on_irods)
        separator = '\n\t\t'
        logging.debug(f"\t\tPrepared metadata { separator.join( [f'A: {a:25} V: {v:20}: U: {u}' for a,v,u in prepared_metadata ] ) }")
        if not self.irods_connector.addMultipleMetadata([irods_item], prepared_metadata):
            logging.error(f'Could not attach metadata to `{experiment_folder_on_irods}`')

        self._attach_to_csv_overview(experiment_folder, prepared_metadata)
        logging.info(f'\t\tAttached metadata to {item_type} `{experiment_folder_on_irods}`')

    def _clean_sample_name(self, sample_name: str) -> str:
        """Mimic the upload cleaning logic: collapse whitespace -> single '_'."""
        return "_".join(sample_name.split())

    def _prepare_metadata(self, metadata, irods_experiment_path):
        prepared_meta = [
            [SYSTEM_NMR_META, f'{datetime.datetime.now()}', ''],
            [SYSTEM_NMR_META_VERSION, nmr_parser.NMR_PARSER_VERSION, '']
        ]

        for (key, value, unit) in metadata:
            if key == 'Parameter_file':
                if self.zipped:
                    value = str(irods_experiment_path)
                else:
                    value = self._get_path_on_irods_server(value)
            if not value:
                value = 'NA'
            prepared_meta.append([f'nmr::{key}', f'{value}', f'{unit}'])
        return prepared_meta

    def _get_path_on_irods_server(self, local_path):
        relative = os.path.relpath(os.path.expanduser(local_path),
                                   self.path_to_local_folder)

        if self.single_experiment:
            # In single mode: the rdms path is given directly, not constructed
            return irods.path.iRODSPath(self.path_to_rdms_folder)

        if not self.zipped or not nmr_parser.is_experiment(local_path):
            return irods.path.iRODSPath(self.path_to_rdms_folder, relative)

        sample_local = os.path.dirname(local_path)
        sample_name = os.path.basename(sample_local)
        exp_name = os.path.basename(local_path)

        cleaned_sample = self._clean_sample_name(sample_name)
        zip_name = f"{cleaned_sample}_{exp_name}.zip"

        relative_to_sample = os.path.relpath(sample_local, self.path_to_local_folder)
        zip_relative = irods.path.iRODSPath(relative_to_sample, zip_name)

        return irods.path.iRODSPath(self.path_to_rdms_folder, zip_relative)

    def _attach_to_csv_overview(self, experiment_folder, metadata):
        if not self.path_to_csv_file:
            return

        metadata.insert(0, ['Experiment', str(experiment_folder), ''])
        self.all_metadata.append(metadata)

        current_keys = [a for a, _, _ in metadata]
        for a in current_keys:
            if a in self.keys and current_keys.count(a) == self.keys.count(a):
                continue

            for _ in range(current_keys.count(a)-self.keys.count(a)):
                self.keys.append(a)

    def print_csv_if_needed(self):
        if not self.path_to_csv_file:
            return

        with open(self.path_to_csv_file, 'w', encoding='UTF8', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(self.keys)

            for metadata_list in self.all_metadata:
                writer.writerow(self._map_current_keys_to_header(metadata_list))

    def _map_current_keys_to_header(self, metadata_list):
        metadata_row = [''] * len(self.keys)

        current_keys = [a for a, _, _ in metadata_list]
        values = [v for _, v, _ in metadata_list]

        for a in current_keys:
            n1 = current_keys.count(a)
            n2 = self.keys.count(a)
            start_index_keys = 0
            start_index_current_keys = 0
            while n2 > 0 and n1 > 0:
                with contextlib.suppress(KeyError):
                    index_in_keys = self.keys.index(a, start_index_keys)
                    current_index = current_keys.index(a, start_index_current_keys)

                    metadata_row[index_in_keys] = values[current_index]

                    start_index_current_keys = current_index + 1
                    start_index_keys = index_in_keys + 1
                    n1 -= 1
                    n2 -= 1

        return metadata_row


# These helper functions stay outside the class (they don't need self)
def get_subdirectories(path):
    try:
        return (f.path for f in os.scandir(path) if f.is_dir())
    except PermissionError:
        logging.warning(f'Directory `{path}` could not be scanned')
        return []


def get_all_experiment_folders(path):
    experiments_list = []
    associated_groups = get_subdirectories(path)
    for associated_group in associated_groups:
        personal_folders = get_subdirectories(associated_group)

        for folder in personal_folders:
            experiments_list.extend(iter(get_subdirectories(folder)))

    return experiments_list
