
import queue
import socket
import struct
import typing as t

from demomgr.threads._threadsig import THREADSIG
from demomgr.threads._base import _StoppableBaseThread


AUTH = 3
AUTH_RESPONSE = 2
EXECCOMMAND = 2
RESPONSE_VALUE = 0

MAKE_SURE = "Is TF2 running with -usercon, +ip 0.0.0.0 (not always required) and +net_start?"

class RCONPacketSizeError(ValueError):
	pass

class RCONPacket:
	def __init__(self, id_, type_, body):
		self.size = len(body) + 10
		self.id = id_
		self.type = type_
		self.body = body

	def as_bytes(self):
		return struct.pack(
			f"<iii{len(self.body)}sxx",
			self.size,
			self.id,
			self.type,
			self.body,
		)

class RCONThread(_StoppableBaseThread):
	"""
	Thread for establishing a RCON connection to a game and sending
	a command.
	The thread is designed to run continuously and receive commands
	as encoded strings through an input queue.
	If it fails at any point, it will disconnect.

	Sent to the output queue:
		SUCCESS(0) when the stoprequest is set after the thread has
				connected to the game.

		FAILURE(0) on any socket operation failure.

		ABORTED(0) when the stoprequest is set before the thread has
				connected to the game.

		CONNECTED(0) when the thread successfully connects to the game.

		INFO_IDX_PARAM(2) for text to display (#TODO issue #31)
			- Slot index to display the text on.
			- Text to display.
	"""
	def __init__(self, queue_in, queue_out, password, port):
		"""
		Thread takes an input queue, an output queue and the following args:
			password <Str>: Password to authenticate with the game.
			port <Int>: Port the game will be open under.
		"""
		self.password = password
		self.port = port

		self._socket = None

		super().__init__(queue_in, queue_out)

	def _attempt_to_create_socket(self, address_tuple) -> socket.socket:
		af, type_, protocol, _, addr = address_tuple
		sock = socket.socket(af, type_, protocol)
		sock.settimeout(3)
		sock.connect(addr)
		return sock

	def _authenticate_on_socket(self, encoded_pwd) -> t.Union[str, None]:
		try:
			authpacket = RCONPacket(622521, AUTH, encoded_pwd)
		except RCONPacketSizeError:
			return "Password too long."

		self.send_packet(authpacket)

		# If the password is invalid, the server may also just refuse to respond, in which case this times out.

		authresponse = self.read_packet() # SERVERDATA_RESPONSE_VALUE
		if authresponse.id != 622521:
			return "Auth response id mismatch."

		authresponse = self.read_packet() # SERVERDATA_AUTH_RESPONSE
		if authresponse.id == -1:
			return "Server refused password."

		self._stopsock(THREADSIG.FAILURE)
		return

	def run(self):
		try:
			encoded_pwd = self.password.encode("utf-8")
		except UnicodeError:
			self.queue_out_put(THREADSIG.INFO_IDX_PARAM, 0, f"Failure encoding password.")
			self.queue_out_put(THREADSIG.FAILURE)
			return

		self.queue_out_put(THREADSIG.INFO_IDX_PARAM, 0, f"Connecting on port {self.port}...")

		potential_targets_seen = set()
		potential_targets = []
		target_gathering_errors = []
		hostnames: t.List[t.Union[str, None]] = ["127.0.0.1", "localhost"]
		try:
			hostnames.append(socket.getfqdn())
		except OSError as last_connection_error:
			target_gathering_errors.append(last_connection_error)
		try:
			hostnames.append(socket.gethostname())
		except OSError as last_connection_error:
			target_gathering_errors.append(last_connection_error)
		hostnames.append(None)

		for hostname in hostnames:
			try:
				addrinfo_entries = socket.getaddrinfo(hostname, self.port, socket.AF_INET)
				for i in addrinfo_entries:
					if i not in potential_targets_seen:
						potential_targets_seen.add(i)
						potential_targets.append(i)
			except OSError as last_connection_error:
				target_gathering_errors.append(last_connection_error)
				continue

		if not potential_targets:
			self.queue_out_put(
				THREADSIG.INFO_IDX_PARAM,
				0,
				f"No connection candidates found. Errors: {target_gathering_errors}",
			)
			self.queue_out_put(THREADSIG.FAILURE)
			return

		last_connection_error = None
		for idx, target_entry in enumerate(potential_targets):
			last_connection_error = None
			progress_str = f"{idx + 1}/{len(potential_targets)}"
			self.queue_out_put(
				THREADSIG.INFO_IDX_PARAM,
				0,
				f"Connecting to candidate {progress_str} (port {self.port})"
			)
			self.queue_out_put(THREADSIG.INFO_IDX_PARAM, 1, "")  # Clear the last authentication message
			try:
				self._socket = self._attempt_to_create_socket(target_entry)
			except OSError as e:
				last_connection_error = e
				continue

			if self.stoprequest.is_set():
				self._stopsock(THREADSIG.ABORTED)
				return

			self.queue_out_put(THREADSIG.INFO_IDX_PARAM, 0, f"Socket connected. ({progress_str})")
			self.queue_out_put(THREADSIG.INFO_IDX_PARAM, 1, "Authenticating...")

			try:
				auth_res = self._authenticate_on_socket(encoded_pwd)
			except Exception as e:
				self.queue_out_put(THREADSIG.INFO_IDX_PARAM, 1, f"Error while authenticating: {e}")
				self._close_socket_if_exists()
				last_connection_error = e
				continue

			if auth_res is not None:
				self.queue_out_put(THREADSIG.INFO_IDX_PARAM, 1, f"Authentication failed: {auth_res}")
				self._close_socket_if_exists()
				continue

			if self.stoprequest.is_set():
				self._stopsock(THREADSIG.ABORTED)
				return

			self.queue_out_put(THREADSIG.CONNECTED)
			self.queue_out_put(THREADSIG.INFO_IDX_PARAM, 0, "Socket connected.")
			self.queue_out_put(THREADSIG.INFO_IDX_PARAM, 1, "Successfully authenticated.")
			break

		if self._socket is None or last_connection_error is not None:
			self.queue_out_put(
				THREADSIG.INFO_IDX_PARAM,
				0,
				(
					f"Failure establishing connection. Tried {len(potential_targets)} "
					f"candidates. {MAKE_SURE} Last error: {last_connection_error}"
				)
			)
			self.queue_out_put(THREADSIG.FAILURE)
			return

		while True:
			try:
				command = self.queue_inp.get(True, 0.1)
			except queue.Empty:
				if self.stoprequest.is_set():
					self._stopsock(THREADSIG.SUCCESS)
					return
				continue

			self.queue_out_put(THREADSIG.INFO_IDX_PARAM, 2, "Sending command...")
			try:
				self.send_packet(RCONPacket(1337, EXECCOMMAND, command))
				# NOTE: There may be an infinite wait here where the thread can not be stopped
				resp = self.read_packet()
				if resp.id != 1337:
					self.queue_out_put(THREADSIG.INFO_IDX_PARAM, 2, "Bad command response id.")
					self._stopsock(THREADSIG.FAILURE)
					return
				self.queue_out_put(THREADSIG.INFO_IDX_PARAM, 2, "Command sent!")
			except Exception as e:
				self.queue_out_put(THREADSIG.INFO_IDX_PARAM, 2, f"Error while sending command: {e}")
				self._stopsock(THREADSIG.FAILURE)
				return

	def read_packet(self):
		"""
		Read an outstanding rcon packet. Am too lazy for multi-package support,
		so it's not supported.
		"""
		packet_header = self._socket.recv(12)

		packet_size, packet_id, packet_type = struct.unpack("<iii", packet_header)
		body = self._socket.recv(packet_size - 8)
		return RCONPacket(packet_id, packet_type, body)

	def send_packet(self, packet):
		"""
		Sends an RCONPacket to the socket.
		"""
		self._socket.sendall(packet.as_bytes())

	def _close_socket_if_exists(self):
		if self._socket is not None:
			self._socket.close()
			self._socket = None

	def _stopsock(self, signal):
		self._close_socket_if_exists()
		self.queue_out_put(signal)
