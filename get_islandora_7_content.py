#!/usr/bin/env python3

"""Script for exporting Islandora 7 content (metadata and OBJ datastreams). See
https://mjordan.github.io/islandora_workbench_docs/exporting_islandora_7_content/
for more info.
"""

import os
import sys

import requests
import argparse
import json
import re
from progress_bar import InitBar
from i7ImportUtilities import i7ImportUtilities, get_metadata_solr_request, DEFAULT_TIMEOUT
import csv
import cProfile
import pstats


utils = None  # Will be initialized in main()
pbar = None  # Will be initialized in main()

class SkipException(Exception):
    """Simple exception to skip a PID."""

    pass


def cleanup_row(row_to_clean: dict) -> dict:
    """Switch single element lists to straight strings and multi-element lists to pipe-delimited strings.
    Parameters:
    row_to_clean: dict: The row to clean.
    -------
    Returns:
    dict: The cleaned row.
    """
    for k, v in row_to_clean.items():
        if isinstance(v, list):
            if len(v) == 1:
                row_to_clean[k] = v[0]
            elif len(v) > 1:
                v = list(set(v))  # Remove duplicates
                row_to_clean[k] = "|".join(v)
    return row_to_clean


def get_rows(query_url) -> list:
    """Get rows from Solr.
    Parameters:
    query_url: str: The Solr query URL.
    -------
    Returns:
    list: A list of rows from Solr as dictionaries.
    """
    try:
        resp = requests.get(url=query_url, allow_redirects=True, timeout=DEFAULT_TIMEOUT)
        if not resp.ok:
            print(f"Error: {resp.status_code}")
            sys.exit()
        return resp.json()["response"]["docs"]
    except requests.exceptions.RequestException as e:
        utils.logger.error(f"Solr Query failed. {e}")
        raise SystemExit(e)


def process_row(row: dict, row_id: int, failed_list: list, headers: list) -> dict:
    """Process a single row from Solr.
    Parameters:
    row: dict: The row to process.
    row_id: int: The current row ID.
    failed_list: list: A running list of failed PIDs.
    -------
    Returns:
    dict: The processed row.
    """
    if row["PID"] in utils.config["pids_to_skip"]:
        raise SkipException()
    rels_ext = utils.parse_rels_ext(row["PID"])
    if rels_ext:
        if "isSequenceNumber" in rels_ext.keys():
            row["sequence"] = str(rels_ext["isSequenceNumber"])
    else:
        failed_list.append(row["PID"])
        utils.logger.error(f"{row['PID']} was unsuccessful.")
        raise SkipException()
    for field_name, field_config in utils.config["metadata_fields"].items():
        # Get custom metadata fields from alternative datastreams.
        metadata_xpath = field_config["xpath"]
        metadata_dsid = field_config["dsid"]
        metadata_value = ""
        if metadata_xpath and metadata_dsid:
            metadata_value = utils.get_metadata_value(
                row["PID"], metadata_dsid, metadata_xpath, False
            )
        row[field_name] = metadata_value
    if utils.config["fetch_files"] or utils.config["get_file_url"]:
        for datastream in utils.config["datastreams"]:
            file = utils.get_i7_asset(row["PID"], datastream)
            if file:
                row["file"] = file
                break
        try:
            file_temp = file
        except UnboundLocalError:
            utils.logger.error(f"File {row['PID']} had none of the desired datastreams ({', '.join(utils.config['datastreams'])}).")

    if utils.config["id_field"] in headers:
        row[utils.config["id_field"]] = utils.config["id_start_number"] + (row_id - 1)
    return cleanup_row(row)


def process_block(
    solr_request_string: str,
    inner_row_count: int,
    failed_list: list,
    headers: list,
    writer: csv.DictWriter,
    inner_step: int = None,
    existing_pids: list = [],
) -> int:
    """Request and process a block of rows from Solr.
    Parameters:
    solr_request_string: str: The base Solr request string.
    inner_row_count: int: The current row count.
    failed_list: list: A running list of failed PIDs.
    inner_step: int: The current step if paginating.
    existing_pids: list: A list of existing PIDs to skip.
    -------
    Returns:
    int: The updated row count.
    """
    if inner_step:
        solr_request_string = re.sub(
            r"start=\d+",
            f"start={inner_step * utils.config['rows']}",
            solr_request_string,
        )
    for row in get_rows(solr_request_string):
        inner_row_count += 1
        pbar(inner_row_count)
        if row["PID"] in existing_pids:
            continue
        try:
            row = process_row(row, inner_row_count, failed_list, headers)
            writer.writerow(row)
        except SkipException:
            continue
    return inner_row_count

def main(config_file: str):
    global utils, pbar
    utils = i7ImportUtilities(config_file)
    config = utils.config

    # Set a local SSL certificate if one is provided in the config file.
    if "local_ssl_cert" in utils.config:
        os.environ["REQUESTS_CA_BUNDLE"] = utils.config["local_ssl_cert"]
    #######################
    # Main program logic. #
    #######################

    if args.metadata_solr_request:
        metadata_solr_request = get_metadata_solr_request(args.metadata_solr_request)
    else:
        metadata_solr_request = utils.get_default_metadata_solr_request()
    if utils.config["secure_ssl_only"] is False:
        requests.packages.urllib3.disable_warnings()
    pretty_print = metadata_solr_request.replace("&", "\n&")
    utils.logger.debug(f"Solr request: {pretty_print}")
    if utils.config["deep_debug"]:
        utils.print_config()

    if utils.config["fetch_files"] is True:
        if not os.path.exists(utils.config["obj_directory"]):
            os.makedirs(utils.config["obj_directory"])

    """Switch to rows=0 to just get the count"""
    num_found = 0
    metadata_solr_request_count = re.sub(r"rows=\d+", "rows=0", metadata_solr_request)
    try:
        metadata_solr_response = requests.get(
            url=metadata_solr_request_count, allow_redirects=True
        )

        if not metadata_solr_response.ok:
            warning = ""
            if len(metadata_solr_request) > 2000:
                warning = (
                    "The default query may be too long for a url request.  See docs"
                )
            message = f"Illegal request: Server returned status of {metadata_solr_response.status_code} \n{warning}"
            print(message)
            utils.logger.error(message)
            sys.exit()

        response = json.loads(metadata_solr_response.content.decode())
        num_found = response["response"]["numFound"]
    except requests.exceptions.RequestException as e:
        utils.logger.error(f"Solr Query failed. {e}")
        raise SystemExit(e)
    if num_found == 0:
        utils.logger.info("No items found.")
        print("No items found. Exiting...")
        sys.exit()

    utils.logger.info(f"Found {num_found} items.")

    headers = utils.get_solr_field_list()
    # We add a 'sequence' column to store the Islandora 7.x property "isSequenceNumberOfxxx"/"isSequenceNumber".
    headers.append("sequence")
    # Add a column to store the files
    headers.append("file")
    if utils.config["id_field"] not in headers:
        headers.insert(0, utils.config["id_field"])
    # Add metadata fields to the headers
    for field in utils.config["metadata_fields"]:
        if field not in headers:
            headers.append(field)
        else:
            utils.logger.error(f"Metadata field: {field} already exists in headers.")
            raise ValueError(f"Metadata field: {field} already exists in headers.")

    # Counter of all rows processed
    row_count = 1
    total_processed = num_found if utils.config["paginate"] else utils.config["rows"]
    existing_pids = []
    pbar = InitBar(title="Exporting Islandora 7 content", size=total_processed)
    if utils.config["resume"] and os.path.exists(utils.config["csv_output_path"]):
        with open(utils.config["csv_output_path"], "r", newline="") as csvfile:
            reader = csv.DictReader(csvfile)
            existing_rows = list(reader)
            row_count = len(existing_rows) + 1
        existing_pids = [row["PID"] for row in existing_rows]
        pbar(row_count - 1)

    # Step counter for pagination
    step = 0
    with open(utils.config["csv_output_path"], "a", newline="") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=headers, extrasaction="ignore")
        if utils.config["resume"] is False or row_count == 1:
            writer.writeheader()
        failed_pids = []
        if config["paginate"]:
            print("Exporting all {0} items".format(num_found))
            while row_count <= num_found:
                max_row = row_count + utils.config["rows"] - 1
                if max_row > num_found:
                    max_row = num_found
                utils.logger.info(
                    f"Processing rows {row_count} to {max_row} of {num_found}"
                )
                row_count = process_block(
                    metadata_solr_request, row_count, failed_pids, headers, writer, inner_step=step, existing_pids=existing_pids
                )
                step += 1
        else:
            print(
                f"Exporting only results {utils.config['start']} to {utils.config['start'] + utils.config['rows']}"
            )
            process_block(metadata_solr_request, row_count, failed_pids, headers, writer, existing_pids=existing_pids)
        if failed_pids:
            output = "The following PIDS returned no data:\n"
            for pid in failed_pids:
                output += f"{pid}\n"
            print(output)
            if utils.config["debug"]:
                with open(utils.config["failure_report"], "w") as f:
                    f.write(output)

if __name__ == "__main__":
    ############################
    # Configuration variables. #
    ############################

    parser = argparse.ArgumentParser(
        description="Generate CSV from Islandora Legacy (7) resources."
    )
    parser.add_argument("--config", required=True, help="Configuration file to use.")
    parser.add_argument('--stats', action='store_true', help='Enable cProfile statistics output.')
    parser.add_argument(
        "--metadata_solr_request",
        required=False,
        help="Option to supply solr metadata request.",
    )
    args = parser.parse_args()
    if args.stats:
        with cProfile.Profile() as pr:
            main(args.config)
        stats = pstats.Stats(pr)
        stats.sort_stats(pstats.SortKey.CUMULATIVE, pstats.SortKey.CALLS)
        stats.print_stats(10)
    else:
        main(args.config)
