#!/usr/bin/env python3

import shutil
from pathlib import Path
import glob
import re
import os
import subprocess
import shlex
import xml.etree.ElementTree as XMLTree
import json
import logging
import urllib.request as request
from patches import patch_activity, patch_server_library, validate_url

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

def command(cmd, description=None):
	logging.info('Executing command: %s', description or cmd)
	subprocess.check_call(cmd, shell=True)

def download_latest(repo, suffix):
	api_request = request.Request(f'https://api.github.com/repos/{repo}/releases/latest')
	with request.urlopen(api_request) as response:
		if response.status != 200:
			raise ValueError(f'Failed to fetch latest release from {repo}: {response.status}')
		data = json.load(response)
	for asset in data['assets']:
		if asset['name'].endswith(suffix):
			download_url = asset['browser_download_url']
			break
	else:
		raise ValueError(f'Cannot find assets in the latest release of {repo}')
	if Path(asset['name']).exists():
		logging.info(f'{asset["name"]} already exists, skipping download.')
		return asset['name']
	logging.info(f'Downloading {asset["name"]} from {download_url}...')
	download_request = request.Request(download_url)
	with request.urlopen(download_request) as response:
		if response.status != 200:
			raise ValueError(f'Failed to download {download_url}: {response.status}')
		with open(asset['name'], 'wb') as f:
			f.write(response.read())
	return asset['name']

def backup_otherwise_original(path):
	bak_path = Path('backup/' + path)
	if bak_path.exists():
		return bak_path
	else:
		return Path('decompiled/' + path)

def make_backup(path):
	bak_path = Path('backup/' + path)
	if bak_path.exists():
		return
	bak_path.parent.mkdir(parents=True, exist_ok=True)
	original_path = Path('decompiled/' + path)
	if original_path.is_dir():
		shutil.copytree(original_path, bak_path)
	else:
		shutil.copy2(original_path, bak_path)

def delete_path(path):
	path = 'decompiled/' + path
	shutil.rmtree(path)
	while True:
		path = os.path.dirname(path)
		if os.listdir(path):
			break
		shutil.rmtree(path)

def replace_in_file(path, replacements):
	bak_path = Path('backup/' + path)
	with open(backup_otherwise_original(path), 'r') as f:
		original = f.read()
	src_path = Path('decompiled/' + path)
	replaced = original
	for pattern, repl in replacements:
		if isinstance(pattern, re.Pattern):
			replaced = pattern.sub(repl, replaced)
		else:
			replaced = replaced.replace(pattern, repl)
	if replaced != original:
		logging.info(f'Patching {src_path}...')
		make_backup(path)
		with open(src_path, 'w') as f:
			f.write(replaced)

def png_size(path):
	with open(path, 'rb') as f:
		header = f.read(24)
		width = int.from_bytes(header[16:20], 'big')
		height = int.from_bytes(header[20:24], 'big')
	return width, height

JAVA_COMMAND = os.getenv('JAVA_COMMAND', 'java')
APK_DIR = Path(os.getenv('APK_DIR', 'apk'))
APKSIGNER_COMMAND = os.getenv('APKSIGNER_COMMAND', 'apksigner')
MIN_SDK_VERSION = int(os.getenv('MIN_SDK_VERSION', '30'))
if MIN_SDK_VERSION < 1:
	raise ValueError('MIN_SDK_VERSION must be a positive API level')
REPLACEMENT_SERVER_URL = os.getenv('REPLACEMENT_SERVER_URL', 'http://127.0.0.1:13839/i-am-so-happy/assets/')
validate_url(REPLACEMENT_SERVER_URL)

# Read the actual input certificate rather than embedding an obsolete signature.
# Use the original APK: merging split APKs invalidates their signing blocks.
apk_files = sorted(APK_DIR.glob('*.apk'))
if not apk_files:
	raise ValueError(f'No input APKs in {APK_DIR}; include the base APK and native ABI splits')
certificate_info = subprocess.check_output(
	shlex.split(APKSIGNER_COMMAND) + ['verify', '--print-certs', str(apk_files[0])], text=True)
signature_digests = re.findall(r'^Signer #\d+ certificate SHA-256 digest: ([0-9a-fA-F]{64})$', certificate_info, re.M)
if len(signature_digests) != 1:
	raise ValueError('Expected one signing certificate in the original APK')
signature_digest = signature_digests[0]

if os.getenv('IMAGEMAGICK_COMMAND', ''):
	IMAGEMAGICK_COMMAND = os.getenv('IMAGEMAGICK_COMMAND')
elif shutil.which('magick'):
	IMAGEMAGICK_COMMAND = 'magick'
elif shutil.which('convert'):
	IMAGEMAGICK_COMMAND = 'convert'
else:
	IMAGEMAGICK_COMMAND = ''

if os.getenv('APKEDITOR_COMMAND', ''):
	APKEDITOR_COMMAND = os.getenv('APKEDITOR_COMMAND')
elif shutil.which('APKEditor'):
	APKEDITOR_COMMAND = 'APKEditor'
else:
	APKEDITOR_COMMAND = f'{JAVA_COMMAND} -jar {download_latest("REAndroid/APKEditor", ".jar")}'

if os.getenv('APKTOOL_COMMAND', ''):
	APKTOOL_COMMAND = os.getenv('APKTOOL_COMMAND')
elif shutil.which('apktool'):
	APKTOOL_COMMAND = 'apktool'
else:
	APKTOOL_COMMAND = f'{JAVA_COMMAND} -jar {download_latest("iBotPeaches/Apktool", ".jar")}'

if os.getenv('SIGNING_COMMAND', ''):
	SIGNING_COMMAND = os.getenv('SIGNING_COMMAND')
else:
	if not Path('keystore.jks').exists():
		logging.info('Generating keystore.jks...')
		command(f'keytool -genkey -v -keystore keystore.jks -alias charwasp -keyalg RSA -keysize 2048 -validity 10000 -storepass 000000 -keypass 000000 -dname "CN=unknown, OU=unknown, O=unknown, L=unknown, ST=unknown, C=unknown"')
	SIGNING_COMMAND = f'{APKSIGNER_COMMAND} sign --verbose --ks keystore.jks --ks-key-alias charwasp --ks-pass pass:000000 --key-pass pass:000000'

# Merge APKs
if Path('merged.apk').exists():
	logging.info('Merged APK already exists, skipping merge step.')
else:
	command(f'{APKEDITOR_COMMAND} merge -i {shlex.quote(str(APK_DIR))} -o merged.apk')

# Decompile APK
if Path('decompiled').exists():
	logging.info('Decompiled directory already exists, skipping decompile step.')
else:
	command(f'{APKTOOL_COMMAND} decode merged.apk -o decompiled')

# Prepare all native and activity patches before writing any of them. Unsupported
# versions/ABIs must stop here instead of silently producing a broken APK.
package_name = XMLTree.parse(backup_otherwise_original('AndroidManifest.xml')).getroot().attrib['package']
new_package_name = package_name + '.charwasp'
activity_paths = glob.glob('smali*/org/cocos2dx/cpp/AppActivity.smali', root_dir='decompiled')
if len(activity_paths) != 1:
	raise ValueError(f'Expected one AppActivity.smali, found {len(activity_paths)}')
activity_path = activity_paths[0]
activity, digest = patch_activity(
	backup_otherwise_original(activity_path).read_text(), package_name, new_package_name, signature_digest)

logging.info('Changing server URL...')
manifests = {}
for manifest_path in glob.glob('assets/*.manifest', root_dir='decompiled'):
	with open(backup_otherwise_original(manifest_path)) as f:
		manifests[manifest_path] = json.load(f)
server_urls = {manifest['packageUrl'] for manifest in manifests.values() if manifest.get('packageUrl')}
if len(server_urls) > 1:
	raise ValueError(f'Conflicting package URLs in asset manifests: {server_urls}')
server_url = next(iter(server_urls), None)
native_patches = []
for file_path in sorted(glob.glob('lib/*/libcocos2dcpp.so', root_dir='decompiled')):
	patched, original_url, kind = patch_server_library(
		backup_otherwise_original(file_path).read_bytes(), REPLACEMENT_SERVER_URL, server_url)
	logging.info('Located %s URL in %s: %s', kind, file_path, original_url)
	if server_url is not None and server_url != original_url:
		raise ValueError(f'Conflicting asset URLs: {server_url} != {original_url}')
	server_url = original_url
	native_patches.append((file_path, patched))
if not native_patches:
	raise ValueError('No libcocos2dcpp.so found; include the native ABI split APKs in apk/')
for file_path, patched in native_patches:
	make_backup(file_path)
	Path('decompiled', file_path).write_bytes(patched)
for manifest_path in manifests:
	replace_in_file(manifest_path, [[server_url, REPLACEMENT_SERVER_URL]])

logging.info('Patching app signature checks (original SHA-256: %s)...', digest)
make_backup(activity_path)
Path('decompiled', activity_path).write_text(activity)

# Change package name
logging.info('Changing package name...')
android_ns = 'http://schemas.android.com/apk/res/android'
XMLTree.register_namespace('android', android_ns)
android = '{' + android_ns + '}'
manifest_tree = XMLTree.parse(backup_otherwise_original('AndroidManifest.xml'))
manifest_root = manifest_tree.getroot()
manifest_root.set('package', new_package_name)
uses_sdk = manifest_root.find('uses-sdk')
if uses_sdk is not None and uses_sdk.get(android + 'minSdkVersion') is not None:
	uses_sdk.set(android + 'minSdkVersion', str(MIN_SDK_VERSION))
for parent in manifest_root.iter():
	for child in list(parent):
		name = child.get(android + 'name', '')
		if name.startswith('com.pairip.licensecheck.') or name == 'com.android.vending.CHECK_LICENSE':
			parent.remove(child)
for element in manifest_root.iter():
	# Component class names retain their original package.
	for attr in ('authorities', 'permission', 'readPermission', 'writePermission'):
		value = element.get(android + attr)
		if value:
			element.set(android + attr, value.replace(package_name, new_package_name))
	if element.tag in ('permission', 'uses-permission', 'permission-tree', 'permission-group'):
		value = element.get(android + 'name', '')
		element.set(android + 'name', value.replace(package_name, new_package_name))
	if element.tag == 'application':
		if element.get(android + 'name') == 'com.pairip.application.Application':
			del element.attrib[android + 'name']
		if REPLACEMENT_SERVER_URL.startswith('http://'):
			element.set(android + 'usesCleartextTraffic', 'true')
make_backup('AndroidManifest.xml')
manifest_tree.write('decompiled/AndroidManifest.xml', encoding='utf-8', xml_declaration=True)
# Apktool restores SDK requirements from this metadata when rebuilding.
replace_in_file('apktool.yml', [
	[re.compile(r'(renameManifestPackage: )null'), r'\1' + new_package_name],
	[re.compile(r'(minSdkVersion:[ \t]*)([\'\"]?)(\d+)\2'),
	 lambda match: f'{match[1]}{match[2]}{MIN_SDK_VERSION}{match[2]}']
])

if REPLACEMENT_SERVER_URL.startswith('http://'):
	# allow cleartext network traffic for non-SSL HTTP server URL
	for file_path in glob.glob('res/xml*/network_security_config.xml', root_dir='decompiled'):
		replace_in_file(file_path, [['cleartextTrafficPermitted="false"', 'cleartextTrafficPermitted="true"']])

# Remove pairip; otherwise cannot launch without Play Services
logging.info('Removing pairip...')
for path in glob.iglob('smali*/com/pairip/licensecheck', recursive=True, root_dir='decompiled'):
	logging.info(f'Removing {path}...')
	make_backup(path)
	delete_path(path)

# Change app icon
if IMAGEMAGICK_COMMAND:
	logging.info('Changing icon...')
	icon_path = 'res/drawable-xhdpi/icon.png'
	logging.info(f'Patching decompiled/{icon_path}...')
	make_backup(icon_path)
	width, height = png_size('backup/' + icon_path)
	command(f'{IMAGEMAGICK_COMMAND} -background none -density 1000 icon.svg -resize {width}x{height} decompiled/{icon_path}')
else:
	logging.info('ImageMagick not found, skipping change of icon.')

# Build APK
command(f'{APKTOOL_COMMAND} build decompiled -o modified.apk')
command(f'{SIGNING_COMMAND} modified.apk', description='Signing modified.apk')
