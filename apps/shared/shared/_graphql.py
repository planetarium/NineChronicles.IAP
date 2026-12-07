import datetime
from typing import Union, Dict, Any, Tuple, Optional

import jwt
from gql import Client
from gql.dsl import DSLSchema, dsl_gql, DSLQuery, DSLMutation
from gql.transport.requests import RequestsHTTPTransport
from graphql import DocumentNode, ExecutionResult

from shared.consts import CURRENCY_LIST


def create_headless_token(jwt_secret: str) -> str:
    """헤드리스 GraphQL 인증용 JWT. `GQL(...)` 은 생성 시 스키마를 통째로 받아오므로(timeout 없음),
    토큰만 필요한 곳(직접 `requests.post` 하는 구매 경로)은 이 함수를 쓴다."""
    iat = datetime.datetime.utcnow()
    return jwt.encode(
        {
            "iat": iat,
            "exp": iat + datetime.timedelta(minutes=1),
            "iss": "planetariumhq.com",
        },
        jwt_secret,
    )


class GQL:
    def __init__(self, url: str, jwt_secret: str = None):
        assert url is not None
        self._url = url
        self.__jwt_secret = jwt_secret
        self.client = None
        self.ds = None
        transport = RequestsHTTPTransport(
            url=self._url, verify=True, retries=2, headers=self.__create_header()
        )
        self.client = Client(transport=transport, fetch_schema_from_transport=True)
        with self.client as _:
            assert self.client.schema is not None
            self.ds = DSLSchema(self.client.schema)

    def create_token(self) -> str:
        return create_headless_token(self.__jwt_secret)

    def __create_header(self):
        return {"Authorization": f"Bearer {self.create_token()}"}

    def execute(self, query: DocumentNode) -> Union[Dict[str, Any], ExecutionResult]:
        with self.client as sess:
            return sess.execute(query)

    def get_next_nonce(self, address: str) -> int:
        """
        Get next Tx Nonce to create Transaction.
        -1 will be returned in case of any error.

        :param str address: 9c Address to get next Nonce.
        :return: Next tx Nonce. In case of any error, `-1` will be returned.
        """
        query = dsl_gql(
            DSLQuery(
                self.ds.StandaloneQuery.transaction.select(
                    self.ds.TransactionHeadlessQuery.nextTxNonce.args(
                        address=address,
                    )
                )
            )
        )
        resp = self.execute(query)

        if "errors" in resp:
            return -1

        return resp["transaction"]["nextTxNonce"]

    def _unload_from_garage(self, pubkey: bytes, nonce: int, **kwargs) -> bytes:
        ts = kwargs.get(
            "timestamp",
            (datetime.datetime.utcnow() + datetime.timedelta(days=1)).isoformat(),
        )
        fav_data = kwargs.get("fav_data")
        avatar_addr = kwargs.get("avatar_addr")
        item_data = kwargs.get("item_data")
        memo = kwargs.get("memo")

        if not fav_data and not item_data:
            raise ValueError("Nothing to unload")

        query = dsl_gql(
            DSLQuery(
                self.ds.StandaloneQuery.actionTxQuery.args(
                    publicKey=pubkey.hex(),
                    nonce=nonce,
                    timestamp=ts,
                ).select(
                    self.ds.ActionTxQuery.unloadFromMyGarages.args(
                        recipientAvatarAddr=avatar_addr,
                        fungibleAssetValues=fav_data,
                        fungibleIdAndCounts=item_data,
                        memo=memo,
                    )
                )
            )
        )
        result = self.execute(query)
        return bytes.fromhex(result["actionTxQuery"]["unloadFromMyGarages"])

    def _claim_items(self, pubkey: bytes, nonce: int, **kwargs) -> bytes:
        ts = kwargs.get(
            "timestamp",
            (datetime.datetime.utcnow() + datetime.timedelta(days=1)).isoformat(),
        )
        claim_data = kwargs.get("claim_data")
        memo = kwargs.get("memo")

        query = dsl_gql(
            DSLQuery(
                self.ds.StandaloneQuery.actionTxQuery.args(
                    publicKey=pubkey.hex(),
                    nonce=nonce,
                    timestamp=ts,
                ).select(
                    self.ds.ActionTxQuery.claimItems.args(
                        claimData=claim_data,
                        memo=memo,
                    )
                )
            )
        )
        result = self.execute(query)
        return bytes.fromhex(result["actionTxQuery"]["unloadFromMyGarages"])

    def _transfer_asset(self, pubkey: bytes, nonce: int, **kwargs) -> bytes:
        ts = kwargs.get(
            "timestamp",
            (datetime.datetime.utcnow() + datetime.timedelta(days=1)).isoformat(),
        )
        sender = kwargs.get("sender")
        recipient = kwargs.get("recipient")
        currency = kwargs.get("currency")
        amount = kwargs.get("amount")
        memo = kwargs.get("memo", "")
        if not (sender and recipient and currency and amount):
            raise ValueError(
                "All params must be exist to execute this action: sender, recipient, currency, amount"
            )
        if currency not in CURRENCY_LIST:
            raise ValueError(
                f"Given currency {currency} it not valid. Please input one of {CURRENCY_LIST}"
            )
        if float(amount) <= 0:
            raise ValueError(
                f"Given amount {amount} is not positive. Please give positive value"
            )

        query = dsl_gql(
            DSLQuery(
                self.ds.StandaloneQuery.actionTxQuery.args(
                    publicKey=pubkey.hex(),
                    nonce=nonce,
                    timestamp=ts,
                ).select(
                    self.ds.ActionTxQuery.transferAsset.args(
                        sender=sender,
                        recipient=recipient,
                        currency=currency,
                        amount=amount,
                        memo=memo,
                    )
                )
            )
        )
        result = self.execute(query)
        return bytes.fromhex(result["actionTxQuery"]["transferAsset"])

    def create_action(
        self, action_type: str, pubkey: bytes, nonce: int, **kwargs
    ) -> bytes:
        fn = getattr(self, f"_{action_type}")
        if not fn:
            raise ValueError(f"Action named {action_type} does not exists.")

        return fn(pubkey, nonce, **kwargs)

    def sign(self, unsigned_tx: bytes, signature: bytes) -> bytes:
        query = dsl_gql(
            DSLQuery(
                self.ds.StandaloneQuery.transaction.select(
                    self.ds.TransactionHeadlessQuery.signTransaction.args(
                        unsignedTransaction=unsigned_tx.hex(), signature=signature.hex()
                    )
                )
            )
        )
        result = self.execute(query)
        return bytes.fromhex(result["transaction"]["signTransaction"])

    def stage(self, signed_tx: bytes) -> Tuple[bool, str, Optional[str]]:
        query = dsl_gql(
            DSLMutation(
                self.ds.StandaloneMutation.stageTransaction.args(payload=signed_tx.hex())
            )
        )
        result = self.execute(query)
        if "errors" in result:
            return False, result["errors"][0]["message"], None
        return True, "", result["stageTransaction"]
