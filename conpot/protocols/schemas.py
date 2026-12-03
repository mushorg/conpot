from schema import Optional, Or, Schema

tftp = Schema(
    {
        "tftp": {
            "enabled": bool,
            "host": str,
            "port": int,
            "tftp_root_path": str,
            "add_src": str,
            "data_fs_subdir": str,
            Optional("max_upload_size"): int,
            Optional("max_total_upload_size"): int,
            Optional("max_upload_files"): int,
        }
    }
)

guardian_ast = Schema(
    {
        "guardian_ast": {
            "enabled": bool,
            "host": str,
            "port": int,
            Optional("device_info"): {
                Optional("vendor_name"): str,
                Optional("product_code"): str,
            },
        }
    }
)

dnp3 = Schema(
    {
        "dnp3": {
            "enabled": bool,
            "host": str,
            "port": int,
            Optional("timeout"): Or(int, float),
            Optional("outstation_address"): int,
            Optional("master_address"): int,
            Optional("unsolicited_enabled"): bool,
            Optional("device_info"): {
                Optional("vendor_name"): str,
                Optional("product_code"): str,
            },
            Optional("binary_inputs"): [
                {
                    "index": int,
                    Optional("value"): bool,
                }
            ],
            Optional("analog_inputs"): [
                {
                    "index": int,
                    Optional("value"): Or(int, float),
                }
            ],
        }
    }
)

kamstrup_management = Schema(
    {
        "kamstrup_management": {
            "enabled": bool,
            "host": str,
            "port": int,
        }
    }
)

ipmi = Schema(
    {
        "ipmi": {
            "enabled": bool,
            "host": str,
            "port": int,
            "device_info": {"device_name": str},
            "user_list": [
                {
                    "user_name": str,
                    "password": str,
                    "privilege": int,
                    "active": bool,
                    "fixed": bool,
                }
            ],
        }
    }
)

enip = Schema(
    {
        "enip": {
            "enabled": bool,
            "host": str,
            "port": int,
            "mode": str,
            "latency": Or(int, float),
            "timeout": Or(int, float),
            "device_info": {
                "VendorId": int,
                "ProductName": str,
                "DeviceType": int,
                "SerialNumber": Or(str, int),
                "ProductRevision": int,
                "ProductCode": int,
            },
            "tags": [
                {
                    "name": str,
                    "type": str,
                    "size": int,
                    "value": Or(str, int, float),
                    "addr": str,
                }
            ],
        }
    }
)

kamstrup_meter = Schema(
    {
        "kamstrup_meter": {
            "enabled": bool,
            "host": str,
            "port": int,
            "communication_address": int,
            Optional("login_pin"): int,
            "registers": [
                {
                    "name": int,
                    "length": int,
                    "units": int,
                    "unknown": int,
                    "value": str,
                }
            ],
        }
    }
)

bacnet = Schema(
    {
        "bacnet": {
            "enabled": bool,
            "host": str,
            "port": int,
            "device_info": dict,
            Optional("object_list"): [
                {
                    "name": str,
                    "properties": dict,
                }
            ],
        }
    }
)

s7comm = Schema(
    {
        "s7comm": {
            "enabled": bool,
            "host": str,
            "port": int,
            Optional("system_status_lists"): [
                {
                    "id": str,
                    "name": str,
                    "items": [
                        {
                            "id": str,
                            Optional("name"): str,
                            Optional("value"): str,
                        }
                    ],
                }
            ],
            Optional("memory_areas"): [
                {
                    "type": str,
                    "name": str,
                    Optional("number"): int,
                    Optional("size"): int,
                }
            ],
        }
    }
)

modbus = Schema(
    {
        "modbus": {
            "enabled": bool,
            "host": str,
            "port": int,
            "mode": str,
            "delay": int,
            Optional("umas_enabled"): bool,
            Optional("umas_cpu_state_key"): str,
            "device_info": {
                "VendorName": str,
                "ProductCode": str,
                "MajorMinorRevision": str,
                Optional("ReportSlaveId"): str,
                Optional("ReportSlaveIdAdditionalData"): str,
            },
            "slaves": [
                {
                    "id": int,
                    Optional("ReportSlaveId"): str,
                    Optional("ReportSlaveIdAdditionalData"): str,
                    "blocks": [
                        {
                            "name": str,
                            "type": str,
                            "starting_address": int,
                            "size": int,
                            Optional("content"): str,
                        }
                    ],
                }
            ],
        }
    }
)

IEC104 = Schema(
    {
        "IEC104": {
            "enabled": bool,
            "host": str,
            "port": int,
            Optional("device_info"): dict,
            "categories": [
                {
                    "name": str,
                    "id": int,
                    "registers": [
                        {
                            "name": str,
                            "value": str,
                            Optional("rel"): str,
                        }
                    ],
                }
            ],
        }
    }
)

snmp = Schema(
    {
        "snmp": {
            "enabled": bool,
            "host": str,
            "port": int,
            Optional("engine_id"): str,
            Optional("config"): [
                {
                    "name": str,
                    "command": str,
                    "value": str,
                }
            ],
            Optional("mibs"): [
                {
                    "name": str,
                    "symbols": [
                        {
                            "name": str,
                            "value": str,
                            Optional("instance"): str,
                        }
                    ],
                }
            ],
        }
    }
)

ftp = Schema(
    {
        "ftp": {
            "enabled": bool,
            "host": str,
            "port": int,
            "device_info": dict,
            "ftp_users": dict,
            "ftp_vfs": dict,
        }
    }
)

http = Schema(
    {
        "http": {
            "enabled": bool,
            "host": str,
            "port": int,
            "global": dict,
            Optional("htdocs"): [dict],
            Optional("statuscodes"): [dict],
        }
    }
)

proxies = Schema(
    {
        "proxies": {
            "enabled": bool,
            "proxy": [
                {
                    "name": str,
                    "host": str,
                    "port": int,
                    "proxy_host": str,
                    "proxy_port": int,
                    Optional("decoder"): str,
                    Optional("keyfile"): str,
                    Optional("certfile"): str,
                    Optional("timeout"): Or(int, float),
                    Optional("idle_timeout"): Or(int, float),
                }
            ],
        }
    }
)

goose = Schema(
    {
        "goose": {
            "enabled": bool,
            "host": str,
            "port": int,
            Optional("appid"): int,
            Optional("gocb_ref"): str,
            Optional("dat_set"): str,
            Optional("go_id"): str,
            Optional("conf_rev"): int,
            Optional("time_allowed_to_live"): int,
            Optional("st_num"): int,
            Optional("sq_num"): int,
            Optional("spdu_number"): int,
            Optional("publish_interval_ms"): Or(int, float),
            Optional("publish_dest"): str,
            Optional("publish_dest_port"): int,
            Optional("multicast_group"): str,
            Optional("all_data"): [
                Or(
                    {"boolean": bool},
                    {"integer": int},
                )
            ],
        }
    }
)

iccp = Schema(
    {
        "iccp": {
            "enabled": bool,
            "host": str,
            "port": int,
            Optional("timeout"): Or(int, float),
            Optional("vendor"): str,
            Optional("model"): str,
            Optional("revision"): str,
            Optional("domain"): str,
            Optional("points"): [
                {
                    "name": str,
                    Optional("type"): Or("boolean", "integer", "float"),
                    Optional("value"): Or(bool, int, float),
                }
            ],
        }
    }
)

opcua = Schema(
    {
        "opcua": {
            "enabled": bool,
            "host": str,
            "port": int,
            Optional("timeout"): Or(int, float),
            Optional("endpoint_path"): str,
            Optional("server_name"): str,
            Optional("namespace_uri"): str,
            Optional("application_uri"): str,
            Optional("opcua_root_path"): str,
            Optional("add_src"): str,
            Optional("data_fs_subdir"): str,
            Optional("variables"): [
                {
                    "name": str,
                    Optional("type"): Or("boolean", "integer", "float", "string"),
                    Optional("value"): Or(bool, int, float, str),
                }
            ],
            Optional("files"): [
                {
                    "name": str,
                    Optional("content"): str,
                    Optional("writable"): bool,
                    Optional("mime_type"): str,
                }
            ],
            Optional("max_file_size"): int,
            Optional("max_handles_per_session"): int,
            Optional("max_handles_total"): int,
        }
    }
)

knxnetip = Schema(
    {
        "knxnetip": {
            "enabled": bool,
            "host": str,
            "port": int,
            Optional("friendly_name"): str,
            Optional("individual_address"): str,
            Optional("serial_number"): str,
            Optional("mac_address"): str,
            Optional("manufacturer_id"): int,
            Optional("medium"): int,
            Optional("device_status"): int,
            Optional("project_installation_id"): int,
            Optional("multicast_group"): str,
        }
    }
)

hartip = Schema(
    {
        "hartip": {
            "enabled": bool,
            "host": str,
            "port": int,
            Optional("timeout"): Or(int, float),
            Optional("manufacturer_id"): int,
            Optional("private_label_distributor"): int,
            Optional("expanded_device_type"): int,
            Optional("device_id"): Or(str, int),
            Optional("long_tag"): str,
            Optional("hart_revision"): int,
            Optional("device_revision"): int,
            Optional("software_revision"): int,
            Optional("hardware_revision"): int,
            Optional("min_preambles"): int,
            Optional("min_preambles_slave"): int,
            Optional("max_device_variables"): int,
            Optional("config_change_counter"): int,
            Optional("extended_device_status"): int,
            Optional("flags"): int,
            Optional("device_profile"): int,
        }
    }
)

ads = Schema(
    {
        "ads": {
            "enabled": bool,
            "host": str,
            "port": int,
            Optional("timeout"): Or(int, float),
            Optional("ams_net_id"): str,
            Optional("ams_port"): int,
            Optional("device_name"): str,
            Optional("version_major"): int,
            Optional("version_minor"): int,
            Optional("version_build"): int,
            Optional("ads_state"): int,
            Optional("device_state"): int,
            Optional("discovery_enabled"): bool,
            Optional("discovery_port"): int,
            Optional("hostname"): str,
            Optional("tc_version_major"): int,
            Optional("tc_version_minor"): int,
            Optional("tc_version_build"): int,
            Optional("os_platform"): int,
            Optional("os_major"): int,
            Optional("os_minor"): int,
            Optional("os_build"): int,
            Optional("os_service_pack"): str,
            Optional("symbols"): [
                {
                    Optional("name"): str,
                    "index_group": int,
                    "index_offset": int,
                    Optional("value_hex"): str,
                }
            ],
        }
    }
)
