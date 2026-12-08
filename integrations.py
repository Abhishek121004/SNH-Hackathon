"""Read-only WooCommerce and Razorpay adapters used by IntentOS."""
from __future__ import annotations

import base64
import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

TIMEOUT_SECONDS = 20
PAGE_SIZE = 100
MAX_PAGES = 100

class IntegrationError(Exception):
    pass

def configured():
    names = ("WOOCOMMERCE_URL", "WOOCOMMERCE_CONSUMER_KEY", "WOOCOMMERCE_CONSUMER_SECRET", "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET")
    return all(os.environ.get(name, "").strip() for name in names)

def configuration_status():
    names = ("WOOCOMMERCE_URL", "WOOCOMMERCE_CONSUMER_KEY", "WOOCOMMERCE_CONSUMER_SECRET", "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET")
    present = [bool(os.environ.get(name, "").strip()) for name in names]
    return {
        "mode": "live" if all(present) else ("demo" if not any(present) else "incomplete"),
        "woocommerce": all(present[:3]),
        "razorpay": all(present[3:]),
        "missing": [name for name, ok in zip(names, present) if not ok],
    }

class JsonApi:
    def __init__(self, base_url, username, password, label):
        self.base_url = base_url.rstrip("/")
        self.label = label
        parsed = urlsplit(self.base_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise IntegrationError(f"{label} must use a valid HTTPS URL.")
        token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        self.authorization = f"Basic {token}"

    def get(self, path, params=None):
        url = self.base_url + path
        if params:
            url += "?" + urlencode(params, doseq=True)
        req = Request(url, headers={"Authorization": self.authorization, "Accept": "application/json", "User-Agent": "WebIntentOS/1.0"})
        try:
            with urlopen(req, timeout=TIMEOUT_SECONDS) as response:
                return json.loads(response.read()), response.headers
        except HTTPError as exc:
            if exc.code in (401, 403):
                raise IntegrationError(f"{self.label} rejected the API credentials or read permissions (HTTP {exc.code}).") from None
            if exc.code == 404:
                raise IntegrationError(f"{self.label} API endpoint was not found (HTTP 404). Check the store URL and API version.") from None
            if exc.code == 429:
                raise IntegrationError(f"{self.label} rate limited the request. Wait briefly and sync again.") from None
            raise IntegrationError(f"{self.label} request failed (HTTP {exc.code}).") from None
        except (URLError, TimeoutError, OSError):
            raise IntegrationError(f"Could not reach {self.label}. Check the HTTPS URL and network access.") from None
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise IntegrationError(f"{self.label} returned a response that was not valid JSON.") from None

class WooCommerce(JsonApi):
    def __init__(self):
        base = os.environ["WOOCOMMERCE_URL"].rstrip("/") + "/wp-json/wc/v3"
        super().__init__(base, os.environ["WOOCOMMERCE_CONSUMER_KEY"], os.environ["WOOCOMMERCE_CONSUMER_SECRET"], "WooCommerce")

    def pages(self, endpoint, params=None):
        collected=[]
        for page in range(1, MAX_PAGES + 1):
            query={"per_page":PAGE_SIZE,"page":page,**(params or {})}
            data,headers=self.get(endpoint,query)
            if not isinstance(data,list): raise IntegrationError(f"WooCommerce {endpoint} response was not a list.")
            collected.extend(data)
            total=int(headers.get("X-WP-TotalPages", page))
            if page >= total or len(data) < PAGE_SIZE: break
        else: raise IntegrationError(f"WooCommerce returned more than {MAX_PAGES * PAGE_SIZE} records; narrow the reporting period and sync again.")
        return collected

    def products(self):
        return self.pages("/products", {"status":"publish", "orderby":"title", "order":"asc"})

    def currency(self):
        data,_=self.get("/settings/general/woocommerce_currency")
        value=str(data.get("value") or "").upper() if isinstance(data,dict) else ""
        if len(value)!=3 or not value.isalpha():
            raise IntegrationError("WooCommerce did not return a valid store currency. Check read access to store settings.")
        return value

    def orders(self, after, before, statuses):
        return self.pages("/orders", {"after":after, "before":before, "status":",".join(statuses), "orderby":"date", "order":"desc"})

    def order(self, order_id):
        data,_=self.get(f"/orders/{int(order_id)}")
        return data

class Razorpay(JsonApi):
    def __init__(self):
        super().__init__("https://api.razorpay.com/v1",os.environ["RAZORPAY_KEY_ID"],os.environ["RAZORPAY_KEY_SECRET"],"Razorpay")

    def payment(self, payment_id):
        if not payment_id.startswith("pay_") or not payment_id[4:].isalnum():
            raise IntegrationError("Enter a Razorpay payment ID such as pay_… or a WooCommerce order ID.")
        data,_=self.get(f"/payments/{payment_id}")
        return data
