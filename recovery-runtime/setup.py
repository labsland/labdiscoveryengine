"""Build the public lifecycle library without importing the LDE web application."""
from pathlib import Path
from setuptools import setup

setup(name='lde-recovery', version='0.2.0',
      description='Component-neutral laboratory lifecycle coordination',
      license='GNU AGPL v3',
      packages=['lde_recovery'],
      package_dir={'lde_recovery': str(Path(__file__).resolve().parent.parent/'labdiscoveryengine/recovery')},
      python_requires='>=3.9', install_requires=['redis>=3.4,<6'])
