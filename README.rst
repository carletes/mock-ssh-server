mock-ssh-server - An SSH server for testing purposes
====================================================

``mock-ssh-server`` packs a Python context manager that implements an SSH
server for testing purposes. It is built on top of `paramiko`_, so it does
not need OpenSSH binaries to be installed.


Sample usage
------------

As a `py.test`_ fixture::

    import os
    import tempfile

    from pytest import fixture

    import mockssh


    @fixture()
    def server():
        users = {
            "sample-user": "/path/to/user-private-key",
        }
        with mockssh.Server(users) as s:
            yield s


    def test_ssh_session(server):
        for uid in server.users:
            with server.client(uid) as c:
                _, stdout, _ = c.exec_command("echo hello")
                assert stdout.read()

    def test_sftp_session(server):
        for uid in server.users:
            target_dir = tempfile.mkdtemp()
            target_fname = os.path.join(target_dir, "foo")
            assert not os.access(target_fname, os.F_OK)

            with server.client(uid) as c:
                sftp = c.open_sftp()
                sftp.put(__file__, target_fname, confirm=True)
                assert os.access(target_fname, os.F_OK)


User configuration
------------------

* Simple string (backward compatible): ``"username": "/path/to/private/key"``
* Key-based with explicit type: ``"username": {"type": "key", "private_key_path": "/path/to/key", "key_type": "ssh-rsa"}``
* Password-based: ``"username": {"type": "password", "password": "mypassword"}``


TCP forwarding
--------------

Authenticated clients can open local TCP forwarding channels (``direct-tcpip``).
For example, with a connected Paramiko client::

    with client.get_transport().open_channel(
        'direct-tcpip', ('127.0.0.1', target_port), ('127.0.0.1', 0)
    ) as channel:
        channel.sendall(b'request')
        channel.shutdown_write()
        chunks = []
        while True:
            chunk = channel.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
        response = b''.join(chunks)

Destinations are reached from the server host. Connection failures are returned
as SSH channel-open failures. Remote forwarding (``tcpip-forward``) is unsupported.

Connecting to a slow destination can delay other channels on the same SSH
connection. The connection timeout is five seconds per resolved address, in
addition to DNS lookup time. Open forwards can continue after the server
context exits, until the client disconnects. Received upload data is drained
after disconnect; a destination that makes no write progress for five seconds
is abandoned so the forwarding thread can exit. For large uploads, close the
forwarding channel and let the destination receive EOF before closing the whole
SSH connection. A whole-connection close can discard bytes still in transit.

Windows
-------

* Commands run in ``cmd.exe``. Only the first line of a command with several
  lines is run.
* Command output may not be UTF-8. ``cmd.exe``'s own commands use the console's
  code page; other programs may use another encoding.
* A command that starts a background process with ``start /b`` only ends once
  that process has ended.
* Over SFTP, files that are read-only or open can't be removed, and a file
  can't be renamed onto an existing one.


Releasing
---------

Maintainers publish by creating a GitHub release with a tag. A full
release goes to PyPI, one marked as a pre-release to TestPyPI. Set the
version in ``pyproject.toml`` first (for a pre-release, for example
``0.10.0rc1``).


.. _paramiko: http://www.paramiko.org/
.. _py.test:  https://docs.pytest.org/en/stable/
