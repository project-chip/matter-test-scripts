#
# Copyright (c) 2023 Project CHIP Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
from typing import Optional

from app.core.config import settings
from app.schemas.test_environment_config import get_th_config_value
from app.test_engine.logger import test_engine_logger as logger
from app.test_engine.models.test_case import TestCase
from app.user_prompt_support import PromptRequest, TextInputPromptRequest
from app.user_prompt_support.user_prompt_support import UserPromptSupport

from ...sdk_tests.support.chip.chip_server import CHIP_TOOL_EXE
from ...sdk_tests.support.sdk_container import SDKContainer

SPL_STR = "[SPL] "

# Matter base38 alphabet
_BASE38_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ-."

# Maps base38 chunk length to the number of bytes it represents.
_BASE38_CHUNK_BYTES = {5: 3, 4: 2, 2: 1}


def _base38_decode(encoded: str) -> bytes:
    """Decode a Matter base38-encoded string to raw bytes.

    Matter base38 encodes groups of bytes as follows:
      - 3 bytes -> 5 characters
      - 2 bytes -> 4 characters
      - 1 byte  -> 2 characters

    Characters within each chunk are ordered from least-significant to
    most-significant value, matching the Matter spec packing convention.

    Args:
        encoded: A base38-encoded string using the Matter alphabet
                 (``0-9``, ``A-Z``, ``-``, ``.``), without the ``MT:`` prefix.

    Returns:
        The decoded payload as a :class:`bytes` object.

    Raises:
        ValueError: If ``encoded`` contains a character outside the base38
                    alphabet, or if a chunk length is not 2, 4, or 5.
    """
    result = bytearray()
    i = 0
    n = len(encoded)

    while i < n:
        remaining = n - i
        if remaining >= 5:
            chunk_size = 5
        elif remaining == 4:
            chunk_size = 4
        elif remaining == 2:
            chunk_size = 2
        else:
            raise ValueError(
                f"Unexpected remaining character count {remaining} at position {i}; "
                "valid trailing chunk sizes are 2 or 4."
            )

        chunk = encoded[i: i + chunk_size]

        # Decode: characters are ordered LSB -> MSB, so accumulate with
        # increasing powers of 38.
        value = 0
        multiplier = 1
        for c in chunk:
            idx = _BASE38_ALPHABET.find(c)
            if idx == -1:
                raise ValueError(
                    f"Character '{c}' at position {i} is not in the base38 alphabet."
                )
            value += idx * multiplier
            multiplier *= 38

        # Extract little-endian bytes.
        for _ in range(_BASE38_CHUNK_BYTES[chunk_size]):
            result.append(value & 0xFF)
            value >>= 8

        i += chunk_size

    return bytes(result)


class ParsedPayload:
    def __init__(
        self,
        version: int,
        rendezvousInfo: int,
        discriminator: int,
        setUpPINCode: int,
        vendorID: int,
        productID: int,
        commissioningFlow: int,
    ):
        self.version = version
        self.rendezvousInfo = rendezvousInfo
        self.discriminator = discriminator
        self.setUpPINCode = setUpPINCode
        self.vendorID = vendorID
        self.productID = productID
        self.commissioningFlow = commissioningFlow


class PayloadParsingError(Exception):
    pass


class InvalidManualPairingCode(Exception):
    pass


class PayloadParsingTestBaseClass(TestCase, UserPromptSupport, object):
    sdk_container: SDKContainer = SDKContainer()

    def _safe_config(self) -> Optional[dict]:
        """`.config`, or None if it's unavailable (e.g. a test double with no
        wired-up project/execution chain). Used by the th_config resolvers below,
        whose contract is to fall back to the env var default rather than raise
        when project config can't be determined."""
        try:
            return self.config
        except Exception:
            return None

    def _container_logs_enabled(self) -> bool:
        """Whether container-operation logging is enabled.

        The project's th_config.enable_container_logs, when explicitly set, decides.
        Otherwise container logs are disabled. Backends that still define the
        instance-wide ENABLE_CONTAINER_LOGS setting keep honouring it as the default;
        newer backends removed it, so it must not be read unconditionally.
        """
        override = get_th_config_value(self._safe_config(), "enable_container_logs")
        if override is not None:
            return bool(override)
        return bool(getattr(settings, "ENABLE_CONTAINER_LOGS", False))

    async def chip_tool_manual_pairing_code_checksum_check(
        self, pairing_code: str, checksum_index: str
    ) -> bool:
        await self.sdk_container.start(
            enable_container_logs=self._container_logs_enabled()
        )
        assert self.sdk_container.is_running()
        checksum_verify_command = "payload verhoeff-verify"
        result = self.sdk_container.send_command(
            f"{checksum_verify_command} {pairing_code} {checksum_index}",
            prefix=CHIP_TOOL_EXE,
            enable_container_logs=self._container_logs_enabled(),
        )
        logger.info(f"chip-tool output : {result}")
        if "INVALID" in result.output.decode("utf-8"):
            return False
        else:
            return True

    def __prepare_output_for_parse(self, result) -> list:
        # The output for payload parse-setup-payload looks like this:
        # '\x1b[0;32m[1724795389.413] [37:37] [SPL] ProductID:         32769\x1b[0m'
        cmd_output = result.output.decode("utf-8")

        # Remove color escape codes: \x1b[0;32m, \x1b[0m and \x1b[0;34m
        cmd_output = cmd_output.replace("\x1b[0;32m", "")
        cmd_output = cmd_output.replace("\x1b[0m", "")
        cmd_output = cmd_output.replace("\x1b[0;34m", "")

        cmd_output = cmd_output.split("\n")
        return cmd_output

    async def chip_tool_parse_onboarding_code(self, code_payload: str) -> ParsedPayload:
        await self.sdk_container.start(
            enable_container_logs=self._container_logs_enabled()
        )
        assert self.sdk_container.is_running()
        qr_code_parse_command = "payload parse-setup-payload"
        result = self.sdk_container.send_command(
            f"{qr_code_parse_command} {code_payload}",
            prefix=CHIP_TOOL_EXE,
            enable_container_logs=self._container_logs_enabled(),
        )
        logger.info(f"chip-tool output : {result}")

        try:
            # Decode output, remove color escape codes and return output as array
            cmd_output = self.__prepare_output_for_parse(result)

            parsed_attributes = {}
            parsed_payload = None
            for output_line in cmd_output:
                attribute_details = output_line.split(":")
                if len(attribute_details) == 3:
                    parameter_value = attribute_details[2]
                    if "(" in parameter_value:
                        parameter_value = parameter_value.split("(")[0]
                    attribute_name = attribute_details[1][
                        attribute_details[1].index(SPL_STR)
                        + len(SPL_STR) : len(attribute_details[1])
                    ]
                    parsed_attributes[attribute_name] = parameter_value
            if (
                "Version" not in parsed_attributes
                or "Discovery Bitmask" not in parsed_attributes
                or "Long discriminator" not in parsed_attributes
                or "Passcode" not in parsed_attributes
                or "VendorID" not in parsed_attributes
                or "ProductID" not in parsed_attributes
                or "Custom flow" not in parsed_attributes
            ):
                raise PayloadParsingError(
                    f"""Error parsing onboarding payload.
                    Missing required payload fields {parsed_attributes}"""
                )

            parsed_payload = ParsedPayload(
                int(parsed_attributes["Version"]),
                int(parsed_attributes["Discovery Bitmask"], 16),
                int(parsed_attributes["Long discriminator"]),
                int(parsed_attributes["Passcode"]),
                int(parsed_attributes["VendorID"]),
                int(parsed_attributes["ProductID"]),
                int(parsed_attributes["Custom flow"]),
            )
        except (AttributeError, UnicodeDecodeError) as error:
            raise PayloadParsingError(
                f"Error decoding onboarding payload. Error {error}"
            )
        self.sdk_container.destroy(
            enable_container_logs=self._container_logs_enabled()
        )
        return parsed_payload

    def create_onboarding_code_payload_prompt(self, code_type: str) -> PromptRequest:
        text_input_param = {
            "prompt": f"Please enter the {code_type} code payload",
            "placeholder_text": "MT:YNJV75HZ00KA0648G00",
        }
        prompt_request = TextInputPromptRequest(**text_input_param)
        return prompt_request

    def create_discriminator_prompt(self) -> PromptRequest:
        text_input_param = {
            "prompt": "Please enter 12-bit discriminator from the device advertisement",
            "placeholder_text": "0xF00",
        }
        prompt_request = TextInputPromptRequest(**text_input_param)
        return prompt_request

    def payload_version_check(self, version: int) -> None:
        if version != 0x0:
            self.mark_step_failure(
                f"Invalid NFC code payload version, detected value: {version}"
            )
            return
        logger.info("Verified QR code payload version: {bin(version)}")

    def payload_rendezvous_capabilities_bit_mask_check(
        self, discovery_capabilities_bitmask: int
    ) -> None:
        DISCOVERY_CAP_BLE = 1 << 1
        DISCOVERY_CAP_IP = 1 << 2
        DISCOVERY_CAP_PAF = 1 << 3
        DISCOVERY_CAP_NTL = 1 << 4
        DISCOVERY_CAP_THREAD = 1 << 5
        ALL_CAPABILITIES_MASK = (
            DISCOVERY_CAP_BLE | DISCOVERY_CAP_IP | DISCOVERY_CAP_PAF | DISCOVERY_CAP_NTL | DISCOVERY_CAP_THREAD
        )

        if ((discovery_capabilities_bitmask & ~ALL_CAPABILITIES_MASK) != 0) or (
            (discovery_capabilities_bitmask & ALL_CAPABILITIES_MASK) == 0
        ):
            self.mark_step_failure(
                f"""Invalid rendezvous capabilities bit mask,
                detected value: {bin(discovery_capabilities_bitmask)}"""
            )
            return
        logger.info(
            f"""Verified rendezvous capabilities bit mask:
            {bin(discovery_capabilities_bitmask)}"""
        )

    async def payload_discriminator_check(self, discriminator: int) -> None:
        prompt_request = self.create_discriminator_prompt()
        prompt_response = await self.invoke_prompt_and_get_str_response(prompt_request)
        discriminator_in_advt_frame = int(prompt_response, 16)
        if discriminator != discriminator_in_advt_frame:
            self.mark_step_failure(
                f"""Discriminator does not matches the value advertized by
                 device during commissioning. Value in advertisement frame
                 {bin(discriminator_in_advt_frame)}, value in QR code payload
                 {bin(discriminator)}"""
            )
            return
        logger.info(f"Verified discriminator bit mask: {bin(discriminator)}")

    def payload_passcode_check(self, passcode: int) -> None:
        if not (0x1 <= passcode <= 0x5F5E0FE):
            self.mark_step_failure(f"Invalid passcode, detected value: {hex(passcode)}")
            return
        logger.info(f"Verified passcode is 27-bit: {hex(passcode)}")
        self.next_step()
        invalid_passcodes = [
            00000000,
            11111111,
            22222222,
            33333333,
            44444444,
            55555555,
            66666666,
            77777777,
            88888888,
            99999999,
            12345678,
            87654321,
        ]
        if (not (0x1 <= passcode <= 0x5F5E0FE)) and (passcode in invalid_passcodes):
            self.mark_step_failure(f"Invalid passcode, detected value: {hex(passcode)}")
            return
        logger.info(f"Verified passcode: {hex(passcode)}")

    def payload_prefix_check(self, code_prefix: str) -> None:
        if code_prefix != "MT:":
            self.mark_step_failure(
                f"Invalid onboarding code prefix, detected value: {code_prefix}"
            )
            return
        logger.info(f"Verified onboarding code prefix: {code_prefix}")

    def vendorid_productid_check(self, vendor_id: int, product_id: int) -> None:
        # Issue#30:Verify Vendor ID and Product ID against Distributed Compliance Ledger
        logger.info(
            f"""TODO: Verified Vendor ID and Product ID, VID:{vendor_id},
            PID:{product_id}"""
        )

    def payload_padding_check(self, qr_code_str: str) -> None:
        """Verify that the packed binary data structure ends with zero padding bits.

        Per the Matter spec, the fixed onboarding payload fields total 84 bits
        (3 version + 16 VID + 16 PID + 2 custom-flow + 8 discovery + 12 discriminator
        + 27 passcode). The structure is padded to the nearest byte boundary (88 bits =
        11 bytes) by appending 4 zero bits. Those padding bits occupy the upper nibble
        of byte 10 of the decoded payload.

        Args:
            qr_code_str: The raw QR code string including the 'MT:' prefix.
        """
        # Strip 'MT:' prefix
        encoded = qr_code_str[3:]

        # Decode the base38-encoded QR code string
        try:
            raw_bytes = _base38_decode(encoded)
        except ValueError as e:
            self.mark_step_failure(f"Failed to base38-decode QR code payload: {e}")
            return

        # Fail step if decoded payload is less than 11 bytes
        if len(raw_bytes) < 11:
            self.mark_step_failure(
                f"Decoded QR code payload is {len(raw_bytes)} byte(s); "
                "expected at least 11 for the fixed-size structure."
            )
            return

        # Fail step if padding bits are not zero
        padding_bits = (raw_bytes[10] >> 4) & 0x0F
        if padding_bits != 0:
            self.mark_step_failure(
                f"Packed binary data structure padding bits are not zero: "
                f"byte 10 = {bin(raw_bytes[10])} (upper nibble = {hex(padding_bits)})"
            )
            return

        logger.info(
            f"Verified packed binary data structure padding: "
            f"byte 10 = {bin(raw_bytes[10])}, padding nibble = 0x0"
        )

    def custom_payload_support_check(self, commissioningFlow: int) -> None:
        if not (0x0 <= commissioningFlow <= 0x02):
            self.mark_step_failure(
                f"Invalid custom flow, detected value: {hex(commissioningFlow)}"
            )
            return
        logger.info(f"Verified custom flow value: {hex(commissioningFlow)}")
