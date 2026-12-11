#!/usr/bin/env python3
#
# This file is part of Superdesk.
#
# Copyright 2013-2020 Sourcefabric z.u. and contributors.
#
# For the full copyright and license information, please see the
# AUTHORS and LICENSE files distributed with this source code, or
# at https://www.sourcefabric.org/superdesk/license

from setuptools import setup, find_packages

LONG_DESCRIPTION = "Superdesk Server Core"

install_requires = [
    "urllib3>=1.26,<3",
    "elasticsearch[async]<7.18",  # we are using oss version on test server
    "aiosmtplib>=5.1.1,<5.2",
    "arrow>=0.4,<=1.4.0",
    "pillow>=9.2,<13.1",
    "pyexiftool>=0.5.6,<0.6",
    "pyexiv2>=2.12.0,<2.16; sys_platform == 'linux'",
    "bcrypt>=3.1.1,<5.1",
    "blinker>=1.3,<1.10",
    "celery[redis]>=5.6.2,<5.8",
    "cerberus>=1.3.2,<1.4",
    "feedparser>=6.0.8,<6.1",
    "hachoir<=3.3.0",
    "HermesCache>=0.10.0,<1.3.0",
    "python-magic>=0.4,<0.5",
    "ldap3>=2.2.4,<2.10",
    "pytz>=2021.3",
    "tzlocal>=5.2",
    "sentry-sdk[quart]>=2.11,<3.0",
    "graypy>=2.1,<2.2",
    "requests>=2.7.0,<3.0",
    "boto3>=1.26,<2.0",
    "websockets>=14.2,<18",
    "PyYAML>=6.0.1",
    "lxml>=6.1.3,<6.3",
    "lxml_html_clean>=0.1.1,<0.5",
    "chardet<6.0",
    "pymongo>=4.9.1,<4.20",
    "croniter<6.1",
    "python-dateutil<2.10",
    "unidecode>=0.04.21,<=1.4.0",
    "authlib>=1.4.1,!=1.6.0,!=1.6.1,<1.10",
    "draftjs-exporter[lxml]>=6.0,<7.4",
    "regex>=2020.7.14,<=2026.11.9",
    "flask-oidc-ex>=0.5.5,<0.7",
    # Fix an issue with MarkupSafe 2.1.0 not exporting `soft_unicode`
    "MarkupSafe>2.1",
    "reportlab>=3.6.11,<5.1",
    "pyjwt>=2.4.0,<2.16",
    "pymemcache>=4.0,<4.1",
    # Async libraries
    "motor>=3.4.0,<4.0",
    # There's a breaking change in 2.13 that's affecting our usage, so pinning to 2.12
    "pydantic>=2.7.4,<2.15",
    # Custom repos, with patches applied
    "eve @ git+https://github.com/superdesk/eve@4b5887726742ee5cd763953602f301eca64eecc4",
    "eve-elastic @ git+https://github.com/superdesk/eve-elastic@8d1c3c4818a39f3e35037fc4ca723041285da80f",
    "quart>=0.19,<0.23",
    "quart_babel>=1.0.7,<1.1",
    "asgiref>=3.8.1",
    "aioboto3>=14.1.0,<16",
    # Patch Quart, Asyncio to work with Flask extensions
    # TODO-ASYNC: Remove this with our own flask patch (as quart-flask-patch also patches asyncio)
    "quart-flask-patch>=0.3.0,<0.4",
    "aiohttp<3.14",  # upload.feature tests are failing due to conflict with aioresponses 0.7.8
    "aioftp>=0.27.2,<0.28",
    "aioimaplib>=2.0.1,<2.1",
]

extras_require = {
    "exiv2": ["pyexiv2>=2.12.0,<2.16"],
    # xmlsec wheels bundle libxml2; keep this compatible with core lxml (6.1.3+).
    "saml": ["python3-saml>=1.16.0,<1.17.0", "xmlsec>=1.3.18,<1.3.19"],
}

package_data = {
    "superdesk": [
        "templates/*.txt",
        "templates/*.html",
        "locators/data/*.json",
        "io/data/*.json",
        "data_updates/*.py",
        "data_updates/*.js",
        "translations/*.po",
        "translations/*.mo",
    ],
    "apps": [
        "prepopulate/*.json",
        "prepopulate/data_init/*.json",
        "io/data/*.json",
    ],
}

setup(
    name="Superdesk-Core",
    version="3.7.dev0",
    description="Superdesk Core library",
    long_description=LONG_DESCRIPTION,
    author="petr jasek",
    author_email="petr.jasek@sourcefabric.org",
    url="https://github.com/superdesk/superdesk-core",
    license="GPLv3",
    platforms=["any"],
    packages=find_packages(exclude=["tests*", "features*"]),
    package_data=package_data,  # type: ignore[arg-type]
    include_package_data=True,
    # setup_requires=["setuptools_scm"],
    install_requires=install_requires,
    extras_require=extras_require,
    python_requires=">=3.12",
    classifiers=[
        "Development Status :: 4 - Beta",
        "Environment :: Web Environment",
        "Intended Audience :: Developers",
        "License :: OSI Approved :: GNU General Public License v3 (GPLv3)",
        "Operating System :: OS Independent",
        "Programming Language :: Python",
        "Programming Language :: Python :: 3",
        "Topic :: Internet :: WWW/HTTP :: Dynamic Content",
    ],
)
