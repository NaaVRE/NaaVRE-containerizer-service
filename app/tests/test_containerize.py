import json
import io
import logging
import os
import subprocess
import tarfile
import uuid
from pathlib import Path
from time import sleep

import requests
import jsonpatch
import yaml
from fastapi.testclient import TestClient
from packaging.version import Version

from app.main import app, _get_containerizer
from app.models.containerizer_payload import ContainerizerPayload

if os.path.exists('resources'):
    base_path = 'resources'
elif os.path.exists('app/tests/resources/'):
    base_path = 'app/tests/resources/'
else:
    raise RuntimeError('cannot find test resources')

json_args_supported_version = Version('v2')

client = TestClient(app)

logging.basicConfig(level=logging.DEBUG)

auth_token = os.getenv('AUTH_TOKEN')


def download_files_from_github(repo_url, download_path):
    repo_parts = repo_url.split('/')
    if len(repo_parts) < 8 or repo_parts[5] != 'tree':
        raise ValueError(f"Unsupported GitHub tree URL: {repo_url}")

    repo_owner = repo_parts[3]
    repo_name = repo_parts[4]
    branch = repo_parts[6]
    directory = '/'.join(repo_parts[7:]).strip('/')
    target_prefix_suffix = f"{directory}/"

    tarball_url = (f"https://codeload.github.com/{repo_owner}/"
                   f"{repo_name}/tar.gz/{branch}")
    response = requests.get(tarball_url, timeout=30)
    if response.status_code != 200:
        raise Exception("Failed to fetch repository archive. Status Code:",
                        response.status_code, "Response:", response.text)

    downloaded_files = 0
    with (tarfile.open(fileobj=io.BytesIO(response.content), mode='r:gz')
          as tar):
        for member in tar.getmembers():
            if not member.isfile():
                continue
            member_path = member.name.split('/', maxsplit=1)
            if len(member_path) != 2:
                continue

            relative_path = member_path[1]
            if not relative_path.startswith(target_prefix_suffix):
                continue

            file_name = relative_path.removeprefix(target_prefix_suffix)
            if '/' in file_name or not file_name:
                continue

            file_obj = tar.extractfile(member)
            if file_obj is None:
                continue

            file_path = os.path.join(download_path, file_name)
            with open(file_path, 'wb') as f:
                f.write(file_obj.read())
            downloaded_files += 1

    if downloaded_files == 0:
        raise Exception(f"Failed to find files in directory '{directory}' "
                        f"for repo URL {repo_url}")


def replace_cell_in_containerize_payload(containerize_payload, cell):
    """ Replace the cell field of containerize_payload with a patched cell

    Replace `containerize_payload['cell']` with `cell`. If
    `containerize_payload['cell_patch']` exists, apply it to `cell`. This
    allows us to model the fact that the client may modify the cell it received
    from /extract_cell before calling /containerize.

    :param containerize_payload: containerize payload (modified in-place)
    :param cell: cell to merge in
    """
    cell_patch = containerize_payload.pop('cell_patch', [])
    cell = jsonpatch.apply_patch(cell, cell_patch)
    containerize_payload['cell'] = cell


def wait_for_containerization(workflow_id=None,
                              virtual_lab=None,
                              wait_for_completion=True):
    containerization_status_response = client.get(
        '/status/' +
        virtual_lab + '/' +
        workflow_id,
        headers={'Authorization': 'Bearer ' + os.getenv('AUTH_TOKEN')},
    )
    sleep_time = 4
    count = 0
    while containerization_status_response.status_code != 200 and \
            count <= 50:
        print(f"Retrying status check for workflow_id: {workflow_id}")
        sleep(sleep_time)
        containerization_status_response = client.get(
            '/status/' +
            virtual_lab + '/' +
            workflow_id,
            headers={'Authorization': 'Bearer ' + os.getenv('AUTH_TOKEN')},
        )
        count += 1
        sleep_time += 2
    if wait_for_completion:
        sleep_time = 4
        count = 0
        while (containerization_status_response.json()['job']['status'] !=
               'completed' and count <= 50):
            sleep(sleep_time)
            containerization_status_response = client.get(
                '/status/' +
                virtual_lab + '/' +
                workflow_id,
                headers={'Authorization': 'Bearer ' + os.getenv('AUTH_TOKEN')},
            )
            assert containerization_status_response.status_code == 200
            count += 1
            sleep_time += 1
        assert (containerization_status_response.json()['job']['status'] ==
                'completed')
        assert containerization_status_response.json()['job'][
                   'conclusion'] == 'success'
    return containerization_status_response


def gen_tests_reference():
    notebook_cells_dir = os.path.join(base_path, 'notebook_cells')
    cells_dirs = [f.path for f in os.scandir(notebook_cells_dir) if f.is_dir()]
    for cell_dir in cells_dirs:
        cell_path = os.path.join(cell_dir, 'cell.json')
        with open(cell_path) as f:
            cell = json.load(f)

        payload_path = os.path.join(cell_dir, 'payload_containerize.json')
        with open(payload_path) as f:
            containerize_payload = json.load(f)

        replace_cell_in_containerize_payload(containerize_payload, cell)
        containerize_payload = ContainerizerPayload(**containerize_payload)

        containerizer = _get_containerizer(containerize_payload)
        cell_source_dir = os.path.join(cell_dir, 'containerized_cell_source')
        os.makedirs(cell_source_dir)

        task_source = containerizer.build_script()
        task_filename = os.path.join(
            cell_source_dir, 'task' + containerizer.file_extension)
        with open(task_filename, 'w') as f:
            f.write(task_source)

        environment_source = containerizer.build_environment()
        environment_filename = os.path.join(
            cell_source_dir, 'environment.yaml')
        with open(environment_filename, 'w') as f:
            f.write(environment_source)

        dockerfile_source = containerizer.build_docker()
        dockerfile_filename = os.path.join(cell_source_dir, 'Dockerfile')
        with open(dockerfile_filename, 'w') as f:
            f.write(dockerfile_source)


class RefContainerizer:
    def __init__(self, cell_dir):
        self.source_dir = os.path.join(cell_dir, 'containerized_cell_source')

    def build_script(self, file_extension):
        filename = os.path.join(self.source_dir, 'task' + file_extension)
        with open(filename) as f:
            source = f.read()
        return source

    def write_script(self, file_extension, script_contents):
        filename = os.path.join(self.source_dir, 'task' + file_extension)
        with open(filename, 'w') as f:
            f.write(script_contents)

    def build_docker(self):
        filename = os.path.join(self.source_dir, 'Dockerfile')
        with open(filename) as f:
            source = f.read()
        return source

    def build_environment(self):
        filename = os.path.join(self.source_dir, 'environment.yaml')
        with open(filename) as f:
            source = f.read()
        return source


def run_script(script=None,
               kernel=None,
               dependencies=None,
               arguments_file=None,
               template_format=None,
               outputs=None,
               expected_outputs=None):
    dependencies = list(filter(lambda x: x not in ['pip', 'nbconvert',
                                                   'papermill', 'ipykernel'],
                               dependencies))
    if not dependencies:
        Path('/tmp/data/').mkdir(exist_ok=True)
        script_path = ''
        cmd = ''
        cmd_args = []
        with open(arguments_file) as f:
            arguments = json.load(f)
        if template_format and Version(
                template_format) >= json_args_supported_version:
            cmd_args.append('--args_json')
            cmd_args.append(arguments_file)
        else:
            for arg in arguments:
                name = arg.get('name')
                value = arg.get('value')
                arg_type = arg.get('type')
                if arg_type == 'list':
                    value = value.strip()
                line = f"--{name}={value}"
                cmd_args.append(line)
        if kernel == 'python' or kernel == 'ipython':
            script_path = '/tmp/test_script' + str(uuid.uuid4()) + '.py'
            with open(script_path, 'w') as f:
                f.write(script)
            cmd = 'python'
        elif kernel == 'IRkernel':
            script = script.replace('setwd(\'/app\')', '')
            script_path = '/tmp/test_script' + str(uuid.uuid4()) + '.R'
            with open(script_path, 'w') as f:
                f.write(script)
            cmd = 'Rscript'
        if script_path and cmd:
            args = [cmd, script_path] + cmd_args
            result = subprocess.run(args, capture_output=True, text=True)
            # Print the commandline command
            print(f"Running command: {args}")
            stderr = result.stderr
            assert result.returncode == 0, (f"Script failed with exit code"
                                            f" {result.returncode} and "
                                            f"error: {stderr}")
            if outputs:
                # Find ID from the arguments list of dicts
                id_value = 0
                for arg in arguments:
                    if arg['name'] == 'id':
                        id_value = arg['value']
                        break
                for output in outputs:
                    output_path = ('/tmp/' + output['name'] + '_' +
                                   str(id_value) + '.json')
                    assert os.path.exists(output_path), (
                        f"Output file {output_path} does not exist.")
                    if expected_outputs:
                        for expected_output in expected_outputs:
                            if expected_output['name'] == output['name']:
                                with open(output_path) as f:
                                    output_data = json.load(f)
                                assert output_data == expected_output['value']
                                assert (type(output_data).__name__ ==
                                        expected_output['type'])


def test_containerize_render():
    notebook_cells_dir = os.path.join(base_path, 'notebook_cells')
    cells_dirs = [f.path for f in os.scandir(notebook_cells_dir) if f.is_dir()]
    for cell_dir in cells_dirs:
        print("Testing containerize render for cell_dir: " + cell_dir)
        if os.path.exists(os.path.join(cell_dir, 'responses.json')):
            with open(os.path.join(cell_dir, 'responses.json')) as f:
                responses_dict = json.load(f)
            # If the cell extraction is supposed to fail continue
            if (responses_dict and
                    responses_dict['extract_cell']['code'] != 200):
                continue

        cell_path = os.path.join(cell_dir, 'cell.json')
        with open(cell_path) as f:
            cell = json.load(f)

        payload_path = os.path.join(cell_dir, 'payload_containerize.json')
        with open(payload_path) as f:
            containerize_payload = json.load(f)
        replace_cell_in_containerize_payload(containerize_payload, cell)
        containerize_payload = ContainerizerPayload(**containerize_payload)

        containerizer = _get_containerizer(containerize_payload)
        script = containerizer.build_script()
        # Helper to load saved references for containerized cell source
        ref_containerized = RefContainerizer(cell_dir)

        # Compare uild script (task.py or task.R)
        ref_script = ref_containerized.build_script(
            containerizer.file_extension
            )

        # Write script to  cell_dir/
        # ref_containerized.write_script(containerizer.file_extension, script)
        assert script == ref_script

        # Dockerfile
        dockerfile = containerizer.build_docker()
        ref_dockerfile = ref_containerized.build_docker()
        assert dockerfile == ref_dockerfile

        # Compare environment source (environment.yaml) to reference.
        # Because the order in which dependencies are listed might change, we
        # convert them to sets before comparing.
        environment = yaml.safe_load(containerizer.build_environment())
        ref_environment = yaml.safe_load(ref_containerized.build_environment())
        ref_dependencies = ref_environment['dependencies']
        dependencies = sorted(filter(
            lambda x: not isinstance(x, dict),
            environment['dependencies']))
        ref_dependencies_sorted = sorted(filter(
            lambda x: not isinstance(x, dict),
            ref_dependencies))
        assert dependencies == ref_dependencies_sorted
        pip_dependencies = list(filter(
            lambda x: isinstance(x, dict),
            environment['dependencies']))
        ref_pip_dependencies = list(filter(
            lambda x: isinstance(x, dict),
            ref_environment['dependencies']))
        assert pip_dependencies == ref_pip_dependencies
        del environment['dependencies']
        del ref_environment['dependencies']
        assert environment == ref_environment
        arguments_path = os.path.join(cell_dir, 'args.json')
        expected_outputs_path = os.path.join(cell_dir, 'expected_outputs.json')
        expected_outputs = None
        if os.path.exists(expected_outputs_path):
            with open(expected_outputs_path) as f:
                expected_outputs = json.load(f)
        if os.path.exists(arguments_path):
            run_script(script=script,
                       kernel=cell['kernel'],
                       dependencies=dependencies,
                       arguments_file=arguments_path,
                       outputs=cell.get('outputs'),
                       template_format=cell['template_format'],
                       expected_outputs=expected_outputs)


def test_containerize_github(cell_dir):
    os.environ['DEBUG'] = 'True'
    cell_path = os.path.join(cell_dir, 'cell.json')
    # Check if responses.json exists
    if os.path.exists(os.path.join(cell_dir, 'responses.json')):
        with open(os.path.join(cell_dir, 'responses.json')) as f:
            responses_dict = json.load(f)
        # If the cell extraction is supposed to fail continue
        if responses_dict['extract_cell']['code'] != 200:
            print(
                f"Skipping containerization test for cell {cell_dir} because "
                f"cell extraction failed with code "
                f""f"{responses_dict['extract_cell']['code']}")
            pass

    with open(cell_path) as f:
        print('Testing containerize for cell: ' + cell_path)
        cell = json.load(f)

    payload_path = os.path.join(cell_dir, 'payload_containerize.json')
    with open(payload_path) as f:
        print('                with payload: ' + payload_path)
        containerizer_json_payload = json.load(f)

    replace_cell_in_containerize_payload(containerizer_json_payload, cell)
    containerizer_json_payload['force_containerize'] = True
    containerize_response = client.post(
        '/containerize/',
        headers={'Authorization': 'Bearer ' + auth_token},
        json=containerizer_json_payload,
    )
    try:
        assert containerize_response.status_code == 200
    except AssertionError:
        print(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerize_response.status_code}")
        logging.error(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerize_response.status_code}")
        raise

    workflow_id = containerize_response.json()['workflow_id']
    assert 'source_url' in containerize_response.json()
    source_url = containerize_response.json()['source_url']
    assert 'title' in cell
    assert cell['title'] in source_url
    containerization_status_response = wait_for_containerization(
        workflow_id=workflow_id,
        virtual_lab=containerizer_json_payload['virtual_lab'],
        wait_for_completion=False)
    try:
        assert containerization_status_response.status_code == 200
    except AssertionError:
        print(f"Failed for workflow_id: {workflow_id}")
        logging.info(f"Failed for workflow_id: {workflow_id}")
        print(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerization_status_response.status_code}")
        logging.error(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerization_status_response.status_code}")
        raise
    containerization_status_response = wait_for_containerization(
        workflow_id=workflow_id,
        virtual_lab=containerizer_json_payload['virtual_lab'],
        wait_for_completion=True)

    try:
        assert (containerization_status_response.json()['job']['status'] ==
                'completed')
    except AssertionError:
        print(f"Failed for workflow_id: {workflow_id}")
        logging.info(f"Failed for workflow_id: {workflow_id}")
        print(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerization_status_response.status_code}")
        logging.error(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerization_status_response.status_code}")
        raise

    try:
        assert containerization_status_response.json()['job'][
                   'conclusion'] == 'success'
    except AssertionError:
        print(f"Failed for workflow_id: {workflow_id}")
        logging.info(f"Failed for workflow_id: {workflow_id}")
        print(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerization_status_response.status_code}")
        logging.error(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerization_status_response.status_code}")
        raise
    # Download files from source_url
    download_path = os.path.join('/tmp', 'downloaded_files')
    os.makedirs(download_path, exist_ok=True)
    download_files_from_github(source_url, download_path)

    # Check if the downloaded files are correct
    if (cell['kernel'].lower() == 'python' or
            cell['kernel'] == 'ipython'):
        assert os.path.exists(os.path.join(download_path, 'task.py'))
    elif cell['kernel'].lower() == 'irkernel' or \
            cell['kernel'].lower() == 'r':
        assert os.path.exists(os.path.join(download_path, 'task.R'))
    # assert task_code in cell['original_source']
    assert os.path.exists(os.path.join(download_path, 'environment.yaml'))
    assert os.path.exists(os.path.join(download_path, 'Dockerfile'))

    containerizer_json_payload.update({'force_containerize': False})
    containerize_response = client.post(
        '/containerize/',
        headers={'Authorization': 'Bearer ' + auth_token},
        json=containerizer_json_payload,
    )
    try:
        assert containerize_response.status_code == 200
    except AssertionError:
        print(f"Failed for workflow_id: {workflow_id}")
        logging.info(f"Failed for workflow_id: {workflow_id}")
        print(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerize_response.status_code}")
        logging.error(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerize_response.status_code}")
        raise

    try:
        assert containerize_response.json()[
                   'dispatched_github_workflow'] is False
    except AssertionError:
        print(f"Failed for workflow_id: {workflow_id}")
        logging.info(f"Failed for workflow_id: {workflow_id}")
        print(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerize_response.status_code}")
        logging.error(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerize_response.status_code}")
        raise

    uid = str(uuid.uuid4())
    containerizer_json_payload['cell']['title'] = 'test_containerize'+uid
    containerizer_json_payload['force_containerize'] = True
    containerize_response = client.post(
        '/containerize/',
        headers={'Authorization': 'Bearer ' + auth_token},
        json=containerizer_json_payload,
    )

    try:
        assert containerize_response.status_code == 200
    except AssertionError:
        print(f"Failed for workflow_id: {workflow_id}")
        logging.info(f"Failed for workflow_id: {workflow_id}")
        print(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerize_response.status_code}")
        logging.error(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerize_response.status_code}")
        raise

    workflow_id = containerize_response.json()['workflow_id']
    source_url = containerize_response.json()['source_url']
    assert containerizer_json_payload['cell']['title'] in source_url
    containerization_status_response = wait_for_containerization(
        workflow_id=workflow_id,
        virtual_lab=containerizer_json_payload['virtual_lab'],
        wait_for_completion=True)

    try:
        assert containerization_status_response.status_code == 200
    except AssertionError:
        print(f"Failed for workflow_id: {workflow_id}")
        logging.info(f"Failed for workflow_id: {workflow_id}")
        print(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerization_status_response.status_code}")
        logging.error(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerization_status_response.status_code}")
        raise
    try:
        assert (containerization_status_response.json()['job']['status'] ==
                'completed')
    except AssertionError:
        print(f"Failed for workflow_id: {workflow_id}")
        logging.info(f"Failed for workflow_id: {workflow_id}")
        print(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerization_status_response.status_code}")
        logging.error(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerization_status_response.status_code}")
        raise
    try:
        assert containerization_status_response.json()['job'][
                   'conclusion'] == 'success'
    except AssertionError:
        print(f"Failed for workflow_id: {workflow_id}")
        logging.info(f"Failed for workflow_id: {workflow_id}")
        print(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerization_status_response.status_code}")
        logging.error(
            f"Assertion failed at line "
            f"{__import__('inspect').currentframe().f_lineno - 3}: "
            f"status_code={containerization_status_response.status_code}")
        raise
    # Download files from source_url
    download_path = os.path.join('/tmp', 'downloaded_files')
    os.makedirs(download_path, exist_ok=True)
    download_files_from_github(source_url, download_path)

    # Check if the downloaded files are correct
    if (cell['kernel'].lower() == 'python' or
            cell['kernel'] == 'ipython'):
        assert os.path.exists(os.path.join(download_path, 'task.py'))
    elif cell['kernel'].lower() == 'irkernel' or \
            cell['kernel'].lower() == 'r':
        assert os.path.exists(os.path.join(download_path, 'task.R'))
    # assert task_code in cell['original_source']
    assert os.path.exists(os.path.join(download_path, 'environment.yaml'))
    assert os.path.exists(os.path.join(download_path, 'Dockerfile'))
