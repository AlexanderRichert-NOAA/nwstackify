# nwstackify

`nwstackify` installs a Spack stack, a Python environment, or both. It looks for
`spack.yaml` in the current directory or `spack/`, and for `requirements.txt`
and `pyproject.toml` in the project root. Run it from the project root or its
`spack/` directory. Use `--requirements FILE` (or `-r FILE`) to use a different
requirements filename, relative to the project root.

When multiple installations are possible, select Spack, a Python input, or
both. The default is Spack plus `pyproject.toml` when available. Selecting a
`pyproject.toml` installs the project itself and its dependencies with pip.
The program prompts for an installation root unless `--install-root` is given.
Press Enter to use `./stack`, relative to the directory where the command was
run. Use `--append-hash` to append the manifest hash to the installation root,
including the default. For example, `--install-root /opt/my-stack --append-hash`
installs into `/opt/my-stack-<hash>`. Alternatively, enter a path containing
`{hash}` at the prompt, such as `/opt/my-stack-{hash}`. If both are used,
the placeholder is replaced without appending another hash.

The hash is based on the contents and types of the selected manifest files. It
does not include referenced files, dependency resolution, or compiler and site
settings.

Use `--exit-if-exists [CODE]` to skip installation when the final installation
directory already exists. The exit code defaults to 0; for example,
`--exit-if-exists 3` exits with code 3. This checks only whether the directory
exists, not whether an earlier installation completed successfully. Without the
option, an existing directory is used as before.

After installation, source `INSTALL_ROOT/view/activate_view.sh` to set
`VIEW_ROOT`, `PATH`, `LD_LIBRARY_PATH`, `CMAKE_PREFIX_PATH`, `PKG_CONFIG_PATH`,
`MANPATH`, and `PYTHONPATH`. Existing values are preserved after the view paths.
For Python alone, the view is a virtual environment; its standard
`bin/activate` script is also available.

For a combined installation, Spack is installed first and pip uses the Python
in its view. Include `python` and either `py-pip` or `py-uv` in the Spack specs;
a warning is printed if Python or both installers are not visibly specified. The
installer prefers `uv` in the Spack view when available, otherwise it uses
pip. Use `--python-installer pip` or `--python-installer uv` to choose
explicitly. For Python-only installations, the default is pip; `uv` must be on
`PATH` when explicitly selected. Packages are installed into the view's normal
Python package and executable directories. Conflicting packages may replace
files in the view, including files linked to Spack-managed installations.

For Spack installations, optional commented `spack-url` and `spack-ref` values
select the checkout; otherwise the upstream Spack repository's `develop` branch
is used. The temporary checkout is normally removed after success and kept
after failure.

## Updating Spack and spack-packages

`nwstackify --update [all|spack|packages]` (or `-u`) does not install anything.
It edits `spack.yaml` in place so that the Spack checkout and/or the builtin
package repository point at the latest commits of their `develop` branches.
Without a value, or with `all`, both are updated; `spack` updates only the
`spack-ref` comment and `packages` updates only the commit for the `builtin`
repository.
