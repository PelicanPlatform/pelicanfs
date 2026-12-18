# PelicanFS

[![DOI](https://zenodo.org/badge/751984532.svg)](https://zenodo.org/doi/10.5281/zenodo.13376216)

## Table of Contents

- [Overview](#overview)
- [Features](#features)
- [Limitations](#limitations)
- [Installation](#installation)
- [Quick Start](#quick-start)
  - [Basic Usage](#basic-usage)
  - [Using the OSDF Scheme](#using-the-osdf-scheme)
- [Object Operations](#object-operations)
  - [Listing Objects and Collections](#listing-objects-and-collections)
  - [Pattern Matching with Glob](#pattern-matching-with-glob)
  - [Reading Objects](#reading-objects)
  - [Writing Objects](#writing-objects)
  - [Downloading Objects](#downloading-objects)
- [Advanced Configuration](#advanced-configuration)
  - [Specifying Endpoints](#specifying-endpoints)
  - [Enabling Direct Reads](#enabling-direct-reads)
  - [Specifying Preferred Caches](#specifying-preferred-caches)
  - [Checksums](#checksums)
- [Authorization](#authorization)
  - [1. Providing a Token via Headers](#1-providing-a-token-via-headers)
  - [2. Environment Variables](#2-environment-variables)
  - [3. Default Token Location](#3-default-token-location)
  - [4. HTCondor Token Discovery](#4-htcondor-token-discovery)
  - [5. OIDC Device Flow (Interactive)](#5-oidc-device-flow-interactive)
  - [Token File Formats](#token-file-formats)
  - [Automatic Token Discovery](#automatic-token-discovery)
  - [Token Scopes](#token-scopes)
  - [Token Validation](#token-validation)
- [Integration with Data Science Libraries](#integration-with-data-science-libraries)
  - [Using with xarray and Zarr](#using-with-xarray-and-zarr)
  - [Using with PyTorch](#using-with-pytorch)
  - [Using with Pandas](#using-with-pandas)
- [Getting an FSMap](#getting-an-fsmap)
- [Monitoring and Debugging](#monitoring-and-debugging)
  - [Access Statistics](#access-statistics)
  - [Transfer Statistics](#transfer-statistics)
  - [Audit Events](#audit-events)
  - [Enabling Debug Logging](#enabling-debug-logging)
- [API Reference](#api-reference)
  - [PelicanFileSystem](#pelicanfilesystem)
  - [OSDFFileSystem](#osdffilesystem)
  - [PelicanMap](#pelicanmap)
- [Examples](#examples)
- [Troubleshooting](#troubleshooting)
- [Contributing](#contributing)
- [License](#license)
- [Citation](#citation)
- [Support](#support)

## Overview

PelicanFS is a filesystem specification (fsspec) implementation for the Pelican Platform. It provides a Python interface to interact with Pelican federations, allowing you to read, write, and manage objects across distributed object storage systems.

For more information about Pelican, see our [main website](https://pelicanplatform.org), [documentation](https://docs.pelicanplatform.org), or [GitHub page](https://github.com/PelicanPlatform/pelican). For more information about fsspec, visit the [filesystem-spec](https://filesystem-spec.readthedocs.io/en/latest/index.html) page.

For comprehensive tutorials and real-world examples using PelicanFS with geoscience datasets, see the [Project Pythia OSDF Cookbook](https://projectpythia.org/osdf-cookbook/).

**Note on Terminology:**
- In URL terminology, `pelican://` and `osdf://` are properly called **schemes**. While fsspec refers to these as "protocols," we use the term "scheme" throughout this documentation for technical accuracy.
- Pelican works with **objects** (analogous to files) and **collections** (analogous to directories), not files and directories. Unlike traditional files, Pelican objects are immutable—once created, their content should not change without renaming, as cached copies won't automatically update. Objects also lack filesystem-specific metadata like permissions or modification timestamps. Collections are organized using namespace prefixes that function hierarchically, similar to directory structures. For more details, see the [Pelican core concepts documentation](https://docs.pelicanplatform.org/about-pelican/core-concepts).

## Features

- **Read Operations**: List, read, and search for objects across Pelican namespaces
- **Write Operations**: Upload objects to Pelican Origins with proper authorization
- **Smart Caching**: Automatic cache selection and fallback for optimal performance
- **Token Management**: Automatic token discovery and validation for authorized operations
- **OIDC Device Flow**: Interactive browser-based authentication via the Pelican CLI as a fallback when no token is found
- **Scheme Support**: Works with both `pelican://` and `osdf://` URL schemes
- **Integration**: Seamless integration with popular data science libraries (xarray, zarr, PyTorch, etc.)
- **Async Support**: Built on async foundations for efficient I/O operations

## Limitations

PelicanFS is built on top of the HTTP fsspec implementation. As such, any functionality that isn't available in the HTTP implementation is also *not* available in PelicanFS. Specifically:
- `rm` (remove objects)
- `cp` (copy objects within the federation - note that downloading objects via `get()` to local files works normally)
- `mkdir` (create collections - Pelican has no standalone collection-creation operation; collections come into existence when objects are uploaded under them with `put()` or `pipe()`)
- `makedirs` (create collection trees - same as `mkdir`)
- `open()` with write modes (`"w"`, `"wb"`, `"a"`, `"x"`, `"+"`, etc.) - use `put()` or `pipe()` to write files instead

These operations will raise a `NotImplementedError` if called.

## Installation

To install PelicanFS from PyPI:

```bash
pip install pelicanfs
```

To install from source:

```bash
git clone https://github.com/PelicanPlatform/pelicanfs.git
cd pelicanfs
pip install -e .
```

## Quick Start

### Basic Usage

Create a `PelicanFileSystem` instance and provide it with your federation's discovery URL:

```python
from pelicanfs import PelicanFileSystem

# Connect to the OSDF federation
pelfs = PelicanFileSystem("pelican://osg-htc.org")

# List objects in a namespace
objects = pelfs.ls("/pelicanplatform/test/")
print(objects)

# Read an object
content = pelfs.cat("/pelicanplatform/test/hello-world.txt")
print(content)
```

With fsspec, a `pelican://` URL also gives the federation, for example `fsspec.open("pelican://osg-htc.org/pelicanplatform/test/hello-world.txt")`. Each federation gets its own filesystem instance. The instance keeps its federation when it is pickled, for example to send it to a Dask worker.

### Using the OSDF Scheme

The Open Science Data Federation (OSDF) is a specific Pelican federation operated by the OSG Consortium. The `osdf://` scheme is a convenience shortcut that automatically connects to the OSDF federation at `osg-htc.org`, so you don't need to specify the discovery URL explicitly.

**OSDFFileSystem vs PelicanFileSystem:** `OSDFFileSystem` is similarly a convenience class that wraps `PelicanFileSystem` and automatically uses `osg-htc.org` as the discovery URL. Using `OSDFFileSystem()` is equivalent to `PelicanFileSystem("pelican://osg-htc.org")`. If you're specifically working with the OSDF federation, `OSDFFileSystem` saves you from having to specify the discovery URL. For other Pelican federations, use `PelicanFileSystem` with the appropriate discovery URL.

```python
from pelicanfs.core import OSDFFileSystem
import fsspec

# Using OSDFFileSystem (automatically connects to osg-htc.org)
osdf = OSDFFileSystem()
objects = osdf.ls("/pelicanplatform/test/")

# Or use fsspec directly with the osdf:// scheme
with fsspec.open("osdf:///pelicanplatform/test/hello-world.txt", "r") as f:
    content = f.read()
    print(content)
```

## Examples

### Repository Examples

See the `examples/` directory for complete working examples:

- `examples/pelicanfs_example.ipynb` - Basic PelicanFS usage
- `examples/pytorch/` - Using PelicanFS with PyTorch for machine learning
- `examples/xarray/` - Using PelicanFS with xarray for scientific data
- `examples/intake/` - Using PelicanFS with Intake catalogs

### Project Pythia OSDF Cookbook

For comprehensive tutorials and real-world geoscience examples, see the [Project Pythia OSDF Cookbook](https://projectpythia.org/osdf-cookbook/), which includes:

- **NCAR GDEX datasets**: Meteorological, atmospheric composition, and oceanographic observations
- **FIU Envistor**: Climate datasets from south Florida
- **NOAA SONAR data**: Fisheries datasets in Zarr format
- **AWS OpenData**: Sentinel-2 satellite imagery
- **Interactive notebooks**: All examples are runnable in Binder or locally

The cookbook demonstrates streaming large scientific datasets using PelicanFS with tools like xarray, Dask, and more.

## Object Operations

### Listing Objects and Collections

**Choosing an approach:** Method 1 (using fsspec.filesystem with schemes) is recommended for most users as it works with any fsspec-compatible code and is portable across different storage backends. Method 2 (using PelicanFileSystem directly) gives you more control when you need to reuse a filesystem instance across multiple operations or access PelicanFS-specific features like getting access statistics.

```python
from pelicanfs import PelicanFileSystem
import fsspec

# Method 1: Using fsspec.filesystem() with schemes (recommended)
fs = fsspec.filesystem("osdf")
objects = fs.ls("/pelicanplatform/test/")

# List with details (size, type, etc.)
objects_detailed = fs.ls("/pelicanplatform/test/", detail=True)

# Recursively find all objects
all_objects = fs.find("/pelicanplatform/test/")

# Find objects with depth limit
objects = fs.find("/pelicanplatform/test/", maxdepth=2)

# Method 2: Using PelicanFileSystem directly (for more control)
pelfs = PelicanFileSystem("pelican://osg-htc.org")
objects = pelfs.ls("/pelicanplatform/test/")
```

A listing fails with `InvalidListing` if the server's reply names anything through `..`, such as `/pelicanplatform/test/../other`. A recursive `get` builds its local paths from the listed names, and a `..` in one could place a file outside the destination. Every operation that lists a collection is affected: `ls`, `find`, `glob`, `walk`, `du`, and a recursive `get` or `cat`. The whole operation fails, and `on_error` does not skip the collection. `isfile` does not raise; it answers `False`.

A listing fails the same way if the reply names anything outside the collection that was listed. A relative name such as `../../outside/x` is resolved against the collection's path before it is checked, so it has no `..` left in it, and is refused as `/outside/x`, a name outside the collection.

A literal `..` in a path you pass yourself is resolved before the request is sent, and is still accepted. A percent-encoded one, `%2e%2e`, is sent to the server as it is, and fails the same way if the server repeats it in the names it lists.

### Pattern Matching with Glob

> [!WARNING]
> Glob operations with `**` patterns can be expensive for large namespaces as they recursively search through all subdirectories. Consider using `maxdepth` to limit the search depth or more specific patterns to reduce the search space.

```python
import fsspec

# Method 1: Using fsspec.filesystem() with schemes (recommended)
fs = fsspec.filesystem("osdf")

# Find all text files in the namespace
txt_objects = fs.glob("/pelicanplatform/**/*.txt")

# Find objects with depth limit
objects = fs.glob("/pelicanplatform/**/*", maxdepth=2)

# Method 2: Using PelicanFileSystem directly
from pelicanfs.core import PelicanFileSystem

pelfs = PelicanFileSystem("pelican://osg-htc.org")
txt_objects = pelfs.glob("/pelicanplatform/**/*.txt")
```

### Reading Objects

```python
import fsspec

# Method 1: Using fsspec.open with schemes (recommended)
with fsspec.open("osdf:///pelicanplatform/test/hello-world.txt", "r") as f:
    data = f.read()
    print(data)

# Method 2: Using fsspec.filesystem() for cat operations
fs = fsspec.filesystem("osdf")

# Read entire object
content = fs.cat("/pelicanplatform/test/hello-world.txt")
print(content)

# Read multiple objects
contents = fs.cat(["/pelicanplatform/test/hello-world.txt", "/pelicanplatform/test/testfile-64M"])

# Method 3: Using PelicanFileSystem directly (for more control)
from pelicanfs.core import PelicanFileSystem

pelfs = PelicanFileSystem("pelican://osg-htc.org")
content = pelfs.cat("/pelicanplatform/test/hello-world.txt")
print(content)
```

### Writing Objects

To upload local files as objects, you need proper authorization (see [Authorization](#authorization) section):

```python
# Note: Replace placeholder paths with your actual file paths, namespace, and token
import fsspec

# Method 1: Using fsspec.filesystem() with authorization (recommended)
fs = fsspec.filesystem("osdf", headers={"Authorization": "Bearer YOUR_TOKEN"})

# Upload a single file
fs.put("/local/path/file.txt", "/namespace/remote/path/object.txt")

# Upload multiple files
fs.put("/local/directory/", "/namespace/remote/path/", recursive=True)

# Method 2: Using PelicanFileSystem directly (for more control)
from pelicanfs.core import PelicanFileSystem

pelfs = PelicanFileSystem("pelican://osg-htc.org", headers={"Authorization": "Bearer YOUR_TOKEN"})
pelfs.put("/local/path/file.txt", "/namespace/remote/path/object.txt")
```

### Downloading Objects

**Reading vs Downloading:** Reading objects (via `cat()`, `open()`) loads data into memory for processing within your Python program. Downloading objects (via `get()`) saves them as files on your local filesystem. Use `get()` when you need persistent local copies; use reading operations for direct data processing.

```python
# Note: Replace '/local/path/' and '/local/directory/' with your actual local destination paths
import fsspec

# Method 1: Using fsspec.filesystem() (recommended)
fs = fsspec.filesystem("osdf")

# Download an object to a local file
fs.get("/pelicanplatform/test/hello-world.txt", "/local/path/file.txt")

# Download multiple objects (note: no trailing slash on source path)
fs.get("/pelicanplatform/test", "/local/directory/", recursive=True)

# Method 2: Using PelicanFileSystem directly
from pelicanfs.core import PelicanFileSystem

pelfs = PelicanFileSystem("pelican://osg-htc.org")
pelfs.get("/pelicanplatform/test/hello-world.txt", "/local/path/file.txt")
```

## Advanced Configuration

### Specifying Endpoints

PelicanFS allows you to control where data is read from, rather than letting the Director automatically select the best Cache.

**Note:** The `direct_reads` and `preferred_caches` settings are mutually exclusive. If `direct_reads=True`, data will always be read from Origins and `preferred_caches` will be ignored. If `direct_reads=False` (the default), then `preferred_caches` will be used if specified.

#### Enabling Direct Reads

Read data directly from Origins, bypassing Caches entirely:

```python
pelfs = PelicanFileSystem("pelican://osg-htc.org", direct_reads=True)
```

This is useful when:
- You're physically close to the Origin server (better network latency)
- Cache performance is poor
- Your workflows don't benefit from object caching/reuse

#### Specifying Preferred Caches

Specify one or more preferred caches to use:

```python
# Note: Replace example cache URLs with actual Cache server URLs from your federation
# Use a single preferred cache
pelfs = PelicanFileSystem("pelican://osg-htc.org", preferred_caches=["https://cache.example.com"])

# Use multiple preferred caches with fallback to Director's list
pelfs = PelicanFileSystem(
    "pelican://osg-htc.org",
    preferred_caches=[
        "https://cache1.example.com",
        "https://cache2.example.com",
        "+",  # Special value: append Director's caches
    ],
)
```

**Important:** If you specify `preferred_caches` without the `"+"` value, PelicanFS will **only** attempt to use your specified Caches and will not fall back to the Director's Cache list. This means if all your preferred Caches fail, the operation will fail rather than trying other available Caches. The Director has knowledge about Cache health, load, and availability—ignoring its recommendations means you lose these benefits.

The special Cache value `"+"` indicates that your preferred Caches should be tried first, followed by the Director's recommended Caches as a fallback.

### Checksums

As the Pelican Go client does, `get()` and `put()` verify each object they transfer. After the transfer, PelicanFS asks the server for the object's checksums ([RFC 3230](https://www.rfc-editor.org/rfc/rfc3230) `Want-Digest`) and compares them with the local file. It knows `md5`, `crc32c`, `crc32` and `sha` (SHA-1). If a checksum is different, it raises `pelicanfs.exceptions.ChecksumMismatch`, and a download removes the local file. A server that reports no checksum is accepted, unless you set `require_checksums=True`. A transfer with a `Range` header or a file object is not verified, and `require_checksums=True` refuses it with `ChecksumMissing`.

```python
fs = PelicanFileSystem("pelican://osg-htc.org", require_checksums=True)
fs.get("/namespace/object.txt", "object.txt")
fs.checksums("/namespace/object.txt")  # {'crc32c': '...'}
```

Set `verify_checksums=False` to skip the extra request per object.

## Authorization

PelicanFS supports token-based authorization for accessing protected namespaces and performing write operations. Tokens are used to verify that you have permission to perform operations on specific namespaces.

**To use authenticated namespaces, you must obtain a valid token from your Pelican federation administrator or token issuer and make it available through one of the discovery methods below.**

Tokens can be provided in multiple ways, checked in the following order of precedence:

### 1. Providing a Token via Headers

You can explicitly provide an authorization token when creating the filesystem:

```python
pelfs = PelicanFileSystem("pelican://osg-htc.org", headers={"Authorization": "Bearer YOUR_TOKEN_HERE"})
```

Or when using fsspec directly:

```python
import fsspec

with fsspec.open("osdf:///namespace/path/file.txt", headers={"Authorization": "Bearer YOUR_TOKEN_HERE"}) as f:
    data = f.read()
```

### 2. Environment Variables

PelicanFS will automatically discover tokens from several environment variables:

#### `BEARER_TOKEN` - Direct token value
```bash
export BEARER_TOKEN="your_token_here"
```

#### `BEARER_TOKEN_FILE` - Path to token file
```bash
export BEARER_TOKEN_FILE="/path/to/token/file"
```

#### `TOKEN` - Path to token file (legacy)
```bash
export TOKEN="/path/to/token/file"
```

### 3. Default Token Location

PelicanFS checks the default bearer token file location (typically `~/.config/htcondor/tokens.d/` or similar, depending on your system configuration).

### 4. HTCondor Token Discovery

For HTCondor environments, PelicanFS will automatically discover tokens from:
- `_CONDOR_CREDS` environment variable
- `.condor_creds` directory in the current working directory

### 5. OIDC Device Flow (Interactive)

If no valid token is found through any of the methods above, PelicanFS can interactively obtain a token using the OIDC device authorization flow. This requires the `pelican` CLI binary to be installed and available on your `PATH`.

When triggered, PelicanFS will:

1. Launch `pelican token fetch` with the appropriate URL and operation flags
2. Display a URL and device code in your terminal
3. Wait for you to authenticate in your browser
4. Extract the resulting token automatically

No extra configuration is needed — the OIDC device flow activates automatically as a last resort when no existing token is found:

```python
from pelicanfs import PelicanFileSystem
import fsspec

# Using PelicanFileSystem directly
pelfs = PelicanFileSystem("pelican://osg-htc.org")
content = pelfs.cat("/protected/namespace/file.txt")

# Using fsspec with the osdf:// scheme
with fsspec.open("osdf:///protected/namespace/file.txt", "r") as f:
    data = f.read()

# Using fsspec.filesystem()
fs = fsspec.filesystem("osdf")
content = fs.cat("/protected/namespace/file.txt")
```

When the device flow is triggered, you will see output similar to:

```
Navigate to the following URL in a browser:

https://federation.example.com/api/v1.0/auth/device?client_id=pelican-client

Enter the following code:
ABCD-EFGH

Waiting for authorization...
```

You may also be prompted for a password to encrypt or decrypt the local token file:

```
Enter a password for the token file:
```

In a Jupyter notebook (Linux and macOS), the same output appears in the cell. The notebook shows the password prompt as a masked input box and shows the authorization URL as a clickable link.

A program that owns the screen, such as a TUI, can show the flow in its own interface (Linux and macOS). Set a handler before the first access:

```python
import pelicanfs


class MyHandler:
    def show(self, text, url=None):
        """One line of output. `url` is the authorization URL, if the line has one."""

    def ask_password(self, prompt):
        """Return the password for the local token file, or None to cancel."""

    def cancelled(self):
        """Return True to stop the flow, for example when the user closes the dialog."""
        return False

    def finish(self, success):
        """The flow ended. `success` is True if a token was obtained."""


pelicanfs.set_auth_handler(MyHandler())
```

All four methods are necessary. The handler applies to all filesystems in the process and replaces the Jupyter behavior. `set_auth_handler(None)` restores the default.

PelicanFS calls the handler from the thread that runs the I/O (not the thread of the caller, unless the filesystem is asynchronous). With an asynchronous filesystem, the handler runs on the event loop thread, so it must not wait on that loop:

- `ask_password` blocks the flow until it returns.
- `cancelled` is polled while PelicanFS waits for `pelican`, but not during `ask_password`.
- `finish` is called once when the flow ends. Use it to close the interface.
- An exception from `show` or `ask_password` stops the flow.

You can configure the timeout (default 300 seconds) for the device flow:

```python
pelfs = PelicanFileSystem("pelican://osg-htc.org", oidc_timeout_seconds=600)
```

> [!NOTE]
> The OIDC device flow requires the [`pelican` CLI](https://docs.pelicanplatform.org) to be installed. If the binary is not found, PelicanFS will skip this method and raise a `NoCredentialsException`.

### Token File Formats

Token files can be in two formats:

**Plain text token:**
```
eyJhbGciOiJFUzI1NiIsImtpZCI6InhyNzZwZzJyTmNVRFNrYXVWRmlDN2owbGxvbWU4NFpsdG44RGMxM0FHVWsiLCJ0eXAiOiJKV1QifQ...
```

**JSON format:**
```json
{
  "access_token": "eyJhbGciOiJFUzI1NiIsImtpZCI6InhyNzZwZzJyTmNVRFNrYXVWRmlDN2owbGxvbWU4NFpsdG44RGMxM0FHVWsiLCJ0eXAiOiJKV1QifQ...",
  "expires_in": 3600
}
```

PelicanFS will automatically extract the `access_token` field from JSON-formatted token files.

### Automatic Token Discovery


When you attempt an operation that requires authorization, PelicanFS will:

1. Check if the namespace requires a token (via the Director response)
2. Search for existing tokens using the discovery methods above (in order of precedence)
3. Validate each discovered token to ensure it:
   - Has not expired
   - Has the correct issuer (matches the namespace's allowed issuers)
   - Has the necessary scopes for the requested operation
   - Is authorized for the specific namespace path
4. Use the first valid token found
5. If no valid token is found, attempt the [OIDC device flow](#5-oidc-device-flow-interactive) as a final fallback (requires the `pelican` CLI)
6. Cache the validated token for subsequent operations

This happens transparently without requiring manual token management. If no valid token is found and the OIDC device flow is unavailable or fails, the operation will fail with a `NoCredentialsException`.

### Token Scopes

PelicanFS validates that discovered tokens have the appropriate scopes for the requested operation. As in the Pelican client, the token profile selects the scope format. A WLCG token has a `wlcg.ver` claim, and a SciTokens2 token has a `ver` claim of `scitoken:2.0`. A token with neither is rejected:
- **Read operations** (`cat`, `open`, `ls`, `glob`, `find`): Require `storage.read:<path>` (WLCG) or `read:<path>` (SciTokens2) scope
- **Write operations** (`put`): Require `storage.create:<path>` or `storage.modify:<path>` (WLCG), or `write:<path>` (SciTokens2) scope

When obtaining tokens from your federation administrator or token issuer, ensure they include the necessary scopes for your intended operations.

### Token Validation

PelicanFS automatically validates tokens to ensure they:
- Have not expired
- Have the correct audience and issuer
- Have the necessary scopes for the requested operation
- Are authorized for the specific namespace path

## Integration with Data Science Libraries

PelicanFS integrates with any Python library that supports FFSpec.

### Using with xarray and Zarr

PelicanFS works with xarray for reading Zarr datasets:

```python
# Note: Replace example paths with actual Zarr dataset paths in your namespace
import xarray as xr

# Method 1: Using the scheme directly (recommended - simplest)
ds = xr.open_dataset("osdf:///namespace/remote/path/dataset.zarr", engine="zarr")

# Method 2: Using PelicanMap (useful for multiple datasets or custom configurations)
from pelicanfs.core import PelicanFileSystem, PelicanMap

pelfs = PelicanFileSystem("pelican://osg-htc.org")
zarr_store = PelicanMap("/namespace/remote/path/dataset.zarr", pelfs=pelfs)
ds = xr.open_dataset(zarr_store, engine="zarr")

# Method 3: Opening multiple datasets with PelicanMap
file1 = PelicanMap("/namespace/remote/path/file1.zarr", pelfs=pelfs)
file2 = PelicanMap("/namespace/remote/path/file2.zarr", pelfs=pelfs)
ds = xr.open_mfdataset([file1, file2], engine="zarr")
```

### Using with PyTorch

PelicanFS can be used to load training data for PyTorch:

```python
# Note: Replace example paths with actual training data paths in your namespace
import torch
from torch.utils.data import Dataset
import fsspec


class PelicanDataset(Dataset):
    def __init__(self, file_paths, fs):
        self.file_paths = file_paths
        self.fs = fs

    def __len__(self):
        return len(self.file_paths)

    def __getitem__(self, idx):
        # Read file using filesystem instance
        data = self.fs.cat(self.file_paths[idx])
        # Process your data here
        return data


# Method 1: Using fsspec.filesystem() (recommended)
fs = fsspec.filesystem("osdf")
files = fs.glob("/namespace/remote/path/**/*.bin")
dataset = PelicanDataset(files, fs)
dataloader = torch.utils.data.DataLoader(dataset, batch_size=32)

# Method 2: Using PelicanFileSystem directly (for more control)
from pelicanfs.core import PelicanFileSystem

pelfs = PelicanFileSystem("pelican://osg-htc.org")
files = pelfs.glob("/namespace/remote/path/**/*.bin")
dataset = PelicanDataset(files, pelfs)
dataloader = torch.utils.data.DataLoader(dataset, batch_size=32)
```

### Using with Pandas

Read CSV and other tabular data formats:

```python
# Note: Replace example path with your actual CSV file path
import pandas as pd
import fsspec

# Method 1: Using fsspec.open with schemes (recommended)
with fsspec.open("osdf:///namespace/remote/path/data.csv", "r") as f:
    df = pd.read_csv(f)

# Method 2: Read directly with pandas (pandas will use fsspec internally)
df = pd.read_csv("osdf:///namespace/remote/path/data.csv")

# Method 3: Using PelicanFileSystem directly
from pelicanfs.core import PelicanFileSystem

pelfs = PelicanFileSystem("pelican://osg-htc.org")
with pelfs.open("/namespace/remote/path/data.csv", "r") as f:
    df = pd.read_csv(f)
```

## Getting an FSMap

Some systems prefer a key-value mapper interface rather than a URL. Use `PelicanMap` for this:

```python
# Note: Replace example path with your actual dataset path
from pelicanfs.core import PelicanFileSystem, PelicanMap

pelfs = PelicanFileSystem("pelican://osg-htc.org")
mapper = PelicanMap("/namespace/remote/path/dataset.zarr", pelfs=pelfs)

# Use with xarray
import xarray as xr

ds = xr.open_dataset(mapper, engine="zarr")
```

**Note:** Use `PelicanMap` instead of fsspec's `get_mapper()` for better compatibility with Pelican's architecture.

## Monitoring and Debugging

### Access Statistics

PelicanFS tracks Cache access statistics to help diagnose performance issues. For each namespace path, it keeps the last three Cache access attempts.

**What the statistics show:**
- **NamespacePath**: The full Cache URL that was accessed
- **Success**: Whether the Cache access succeeded (`True`) or failed (`False`)
- **Error**: The exception type if the access failed (only shown on failures)

This helps identify:
- Which Caches are being used for your requests
- Cache reliability and failure patterns
- Whether Cache fallback is working correctly

**Example usage:**

```python
from pelicanfs.core import PelicanFileSystem

pelfs = PelicanFileSystem("pelican://osg-htc.org")

# Perform some operations
pelfs.cat("/pelicanplatform/test/hello-world.txt")
pelfs.cat("/pelicanplatform/test/hello-world.txt")  # Second access
pelfs.cat("/pelicanplatform/test/hello-world.txt")  # Third access

# Get access statistics object
stats = pelfs.get_access_data()

# Get responses for a specific path
responses, has_data = stats.get_responses("/pelicanplatform/test/hello-world.txt")

if has_data:
    for resp in responses:
        print(resp)

# Print all statistics in a readable format
stats.print()
```

**Example output:**

```
{NamespacePath: https://cache1.example.com/pelicanplatform/test/hello-world.txt, Success: True}
{NamespacePath: https://cache1.example.com/pelicanplatform/test/hello-world.txt, Success: True}
{NamespacePath: https://cache2.example.com/pelicanplatform/test/hello-world.txt, Success: False, Error: <class 'aiohttp.client_exceptions.ClientConnectorError'>}
/pelicanplatform/test/hello-world.txt: {NamespacePath: https://cache1.example.com/pelicanplatform/test/hello-world.txt, Success: True} {NamespacePath: https://cache1.example.com/pelicanplatform/test/hello-world.txt, Success: True} {NamespacePath: https://cache2.example.com/pelicanplatform/test/hello-world.txt, Success: False, Error: <class 'aiohttp.client_exceptions.ClientConnectorError'>}
```

### Transfer Statistics

`get_transfer_stats()` returns totals for the filesystem object, from its creation to the time of the call:

```python
stats = pelfs.get_transfer_stats()

stats.requests  # HTTP requests, with each cache attempt counted
stats.average_rate  # bytes per second while an operation was active
stats.request_success_rate  # fraction of HTTP requests that succeeded
stats.operation_success_rate  # fraction of operations that succeeded after retries
stats.responses  # Counter of responses by (server, method, status)
stats.cache_busy_seconds  # dict of read time by cache
stats.cache_bytes_read  # Counter of bytes read by cache
stats.cache_read_rates  # dict of bytes per second by cache
```

An operation is one `cat_file`, `get_file`, `put_file`, or `read` call on an open file. The object also has `failed_requests`, `operations`, `failed_operations`, `bytes_read`, `bytes_written`, and `busy_seconds`. A rate is `None` until there is data for it.

- A missing object (404) is not a failure.
- A failed cache attempt that a retry recovers from lowers the request rate, but not the operation rate.
- A failure while reading a response body lowers only the operation rate.
- `responses` has keys such as `("https://cache.example.com:8443", "GET", 200)`, for every server, including the director. Each redirect hop counts. `ResponseFailure.NO_RESPONSE` replaces the status if a request got no response. A body that breaks off adds a `ResponseFailure.BODY` entry for `GET`, beside the status that came with its headers.
- `busy_seconds` is the time that one or more operations were active, so concurrent transfers do not lower the average rate.
- `cache_busy_seconds` has keys in the same server form, and counts overlapping reads on a cache once. It includes failed attempts, and excludes uploads, which have no cache. A direct read appears under its origin.
- `cache_read_rates` divides `cache_bytes_read` by `cache_busy_seconds`. A cache that only failed has a rate of `0.0`.
- For open files, `bytes_read` counts the bytes given to the caller, not the bytes fsspec fetched for its read-ahead cache.
- Totals are per process. Each Dask worker keeps its own.

### Audit Events

PelicanFS raises [`sys.audit`](https://docs.python.org/3/library/sys.html#sys.audit) events, which a hook from `sys.addaudithook` can record. Each event occurs before its operation, and a hook can stop the operation with an exception. Hook exceptions propagate even when a walk or bulk read is configured to omit errors.

| Event | Arguments | Occurs before |
| --- | --- | --- |
| `pelicanfs.discover` | `url` | A request for federation metadata |
| `pelicanfs.read` | `path`, `url` | An access attempt at a selected Cache or Origin: read, open, info, or exists |
| `pelicanfs.write` | `path`, `url` | An upload to an Origin |
| `pelicanfs.list` | `path`, `url` | A listing or collection check at a collections endpoint |
| `pelicanfs.token.prepare` | `url`, `operation` | Authentication preparation for a namespace that requires a token |
| `pelicanfs.token.acquire` | `url`, `operation` | A search for a token, which can start the OIDC device flow |

Arguments do not contain tokens: PelicanFS removes the query string and credentials from paths and URLs. `url` is the resolved URL and `operation` is a `TokenOperation` name such as `TokenRead`. Python's own events cover local token files (`open`) and the `pelican` binary (`subprocess.Popen`).

`pelicanfs.read` occurs once per selected-endpoint attempt, including retries at another Cache. Opening a file raises this event; subsequent reads from that open file do not, unless they switch Caches. It is not an event for each HTTP request.

`pelicanfs.token.prepare` can occur before a token is available. It does not report each request that carries credentials, including WebDAV requests and caller-supplied headers.

To find a Cache, PelicanFS sends a `HEAD` request before `pelicanfs.read` occurs, and this request can carry a token. To control the hosts that receive a request, use the `socket.connect` event. Audit hooks are not a sandbox.

```python
import sys


def audit(event, args):
    if event.startswith("pelicanfs."):
        print(event, args)


sys.addaudithook(audit)
```

### Enabling Debug Logging

Enable detailed logging to troubleshoot issues:

```python
import logging

# Set logging level for PelicanFS
logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger("fsspec.pelican")
logger.setLevel(logging.DEBUG)
```

**Logging levels and what they show:**
- `TRACE` (level 5): Token call flow, including allowed issuers and the required and token scopes. Tokens appear as JWT header and payload, which contain claims such as `sub`. The signature is not logged. Enable with `logger.setLevel(5)`
- `DEBUG`: Detailed information including cache URLs being tried, token discovery, reasons for token rejection, Director responses, each HTTP request with its status and duration, and the start and end of each operation
- `INFO`: OIDC device flow progress
- `WARNING`: Issues that don't prevent operation but may indicate problems (e.g., falling back to alternate caches)
- `ERROR`: Operation failures and exceptions

Each log line inside an operation starts with its ID, such as `[a1b2c3]`. In a bulk operation, each object gets a child ID, such as `[a1b2c3.2]`, so you can follow one object with a search for its ID. Requests that a file object makes after `open()` returns have no ID.

Query string values, such as `authz` tokens, appear as `<redacted>` in `fsspec.pelican` and `fsspec.http` logs, in `get_access_data()`, and in errors raised for failed reads and uploads.

## API Reference

### PelicanFileSystem

Main class for interacting with Pelican federations.

#### Constructor Parameters

- `federation_discovery_url` (str): The Pelican federation discovery URL (e.g., `"pelican://osg-htc.org"`)
- `direct_reads` (bool, optional): If `True`, read directly from Origins instead of Caches. Default: `False`
- `preferred_caches` (list, optional): List of preferred Cache URLs. Use `"+"` to append Director's Caches
- `headers` (dict, optional): HTTP headers to include in requests. Use for authorization: `{"Authorization": "Bearer TOKEN"}`
- `oidc_timeout_seconds` (int, optional): Timeout in seconds for the OIDC device flow. Default: `300`
- `use_listings_cache` (bool, optional): Enable caching of directory listings. Default: `False`
- `verify_checksums` (bool, optional): Compare the checksums of downloaded and uploaded objects with the checksums the server reports. Default: `True`
- `require_checksums` (bool, optional): Raise `ChecksumMissing` if the server reports no checksum to compare. Implies `verify_checksums`. Default: `False`
- `asynchronous` (bool, optional): Use async mode. Default: `False`
- `**kwargs`: Additional arguments passed to the underlying HTTP filesystem

#### Methods

##### Object Operations

- `ls(path, detail=True, **kwargs)` - List objects in a collection
- `cat(path, recursive=False, on_error="raise", **kwargs)` - Read object contents
- `open(path, mode, **kwargs)` - Open an object for reading (write modes not supported; use `put()` instead)
- `glob(path, maxdepth=None, **kwargs)` - Find objects matching a pattern
- `find(path, maxdepth=None, withdirs=False, **kwargs)` - Recursively list all objects
- `put(lpath, rpath, recursive=False, **kwargs)` - Upload local file(s) as remote object(s)
- `get(rpath, lpath, recursive=False, **kwargs)` - Download remote object(s) to local file(s)

##### Utility Methods

- `get_access_data()` - Get Cache access statistics
- `info(path, **kwargs)` - Get detailed information about an object
- `checksums(path)` - Get the checksums the server reports for an object, as a dict of hex strings, such as `{"crc32c": "ce8f3c63"}`
- `exists(path, **kwargs)` - Check if a path exists
- `isfile(path, **kwargs)` - Check if a path is an object
- `isdir(path, **kwargs)` - Check if a path is a collection

### OSDFFileSystem

Convenience class that automatically connects to the OSDF federation (which uses `osg-htc.org` for its discovery URL).

```python
from pelicanfs.core import OSDFFileSystem

# Equivalent to PelicanFileSystem("pelican://osg-htc.org")
osdf = OSDFFileSystem()
```

### PelicanMap

Create a filesystem mapper for use with libraries like xarray.

```python
PelicanMap(root, pelfs, check=False, create=False)
```

**Parameters:**
- `root` (str): The namespace path within Pelican to use as the base of this mapper (e.g., `/namespace/path/dataset.zarr`). This acts like a mount point - paths within the mapper are relative to this base path.
- `pelfs` (PelicanFileSystem): An initialized PelicanFileSystem instance
- `check` (bool, optional): Check if the path exists. Default: `False`
- `create` (bool, optional): Inherited from fsspec's FSMap but not functional in PelicanFS (operations like `mkdir` are not supported). Default: `False`

## Troubleshooting

### Common Issues

**Problem:** `NoAvailableSource` error when trying to access a file

**Solution:** This usually means no Cache or Origin is available for the namespace. The error message lists each Cache tried and why it failed. If the Director itself returned an error status, you get `DirectorError`, a subclass of `NoAvailableSource`. If the Director returns 404, no namespace of the federation serves the path. Then you get `NamespaceNotFound`, which is a `DirectorError` and also a `FileNotFoundError`, and `exists()` returns `False`. Check:
- The namespace path is correct
- The federation URL is correct
- Network connectivity to the federation
- Try enabling `direct_reads=True` to bypass Caches

**Problem:** `403 Forbidden` or authorization errors

**Solution:**
- Ensure you've provided a valid token via the `headers` parameter or one of the other token discovery methods (see [Authorization](#authorization))
- Verify the token hasn't expired

**Problem:** Slow performance

**Solution:**
- Enable `use_listings_cache=True` if you're doing many directory listings

**Problem:** `NotImplementedError` for certain operations

**Solution:** PelicanFS doesn't support `rm`, `cp`, `mkdir`, or `makedirs` operations as they're not available in the underlying HTTP filesystem. Use alternative approaches or the Pelican command-line tools.

## Contributing

Contributions are welcome! Please see our [GitHub repository](https://github.com/PelicanPlatform/pelicanfs) for reporting issues and submitting pull requests.

## License

PelicanFS is licensed under the Apache License 2.0. See the LICENSE file for details.

## Citation

If you use PelicanFS in your research, please cite:

```bibtex
@software{pelicanfs,
  author = {Pelican Platform Team},
  title = {PelicanFS: A filesystem interface for the Pelican Platform},
  year = {2024},
  doi = {10.5281/zenodo.13376216},
  url = {https://github.com/PelicanPlatform/pelicanfs}
}
```

## Support

For questions, issues, or support:
- Open an issue on [GitHub](https://github.com/PelicanPlatform/pelicanfs/issues)
- Join our [community discussions](https://github.com/PelicanPlatform/pelican/discussions)
- Visit the [Pelican Platform website](https://pelicanplatform.org)
