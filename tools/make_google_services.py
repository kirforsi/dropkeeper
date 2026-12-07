#!/usr/bin/env python3
"""The app applies the Google Services plugin, which refuses to build without google-services.json.
This writes a placeholder (no real Firebase project): analytics/crash reporting simply do nothing.
usage: make_google_services.py <output-path>"""
import json, sys
ids = ["com.dropgram.keeper", "com.dropgram.keeper.debug", "com.dropgram.keeper.beta", "com.dropgram.keeper.uk",
       "com.dropgram.keeper.uk.debug", "com.dropgram.keeper.uk.beta"]
clients = [{"client_info": {"mobilesdk_app_id": f"1:100000000001:android:{i:020x}", "android_client_info": {"package_name": p}},
            "oauth_client": [], "api_key": [{"current_key": "AIzaSyDropKeeperPlaceholder000000000000"}],
            "services": {"appinvite_service": {"other_platform_oauth_client": []}}} for i, p in enumerate(ids, 1)]
json.dump({"project_info": {"project_number": "100000000001", "project_id": "dropkeeper-placeholder",
                            "storage_bucket": "dropkeeper-placeholder.appspot.com"}, "client": clients, "configuration_version": "1"},
          open(sys.argv[1], "w"), indent=2)
