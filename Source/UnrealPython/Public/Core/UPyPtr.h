
#pragma once

#include "UPyCommon.h"
#include "Misc/AssertionMacros.h"


/** Wrapper that handles the ref-counting of the contained Python object */
template <typename TPythonType>
class  TUPyPtr
{
public:
	template <typename>
	friend class TUPyPtr;

	/** Create a null pointer */
	TUPyPtr()
		: Ptr(nullptr)
	{
	}

	/** Copy a pointer */
	TUPyPtr(const TUPyPtr& InOther)
		: Ptr(InOther.Ptr)
	{
		Py_XINCREF(Ptr);
	}

	/** Copy a pointer */
	template <typename TOtherPythonType>
	TUPyPtr(const TUPyPtr<TOtherPythonType>& InOther)
		: Ptr(InOther.Ptr)
	{
		Py_XINCREF(Ptr);
	}

	/** Move a pointer */
	TUPyPtr(TUPyPtr&& InOther)
		: Ptr(InOther.Ptr)
	{
		InOther.Ptr = nullptr;
	}

	/** Move a pointer */
	template <typename TOtherPythonType>
	TUPyPtr(TUPyPtr<TOtherPythonType>&& InOther)
		: Ptr(InOther.Ptr)
	{
		InOther.Ptr = nullptr;
	}

	/** Release our reference to this object */
	~TUPyPtr()
	{
		Reset();
	}

	/** Create a pointer from the given object, incrementing its reference count */
	static TUPyPtr NewReference(TPythonType* InPtr)
	{
		return TUPyPtr(InPtr, true);
	}

	/** Create a pointer from the given object, leaving its reference count alone */
	static TUPyPtr StealReference(TPythonType* InPtr)
	{
		return TUPyPtr(InPtr, false);
	}

	/** Copy a pointer */
	TUPyPtr& operator=(const TUPyPtr& InOther)
	{
		if (this != &InOther)
		{
			TPythonType* NewPtr = InOther.Ptr;
			Py_XINCREF(NewPtr);
			TPythonType* OldPtr = Ptr;
			Ptr = NewPtr;
			Py_XDECREF(OldPtr);
		}
		return *this;
	}

	/** Copy a pointer */
	template <typename TOtherPythonType>
	TUPyPtr& operator=(const TUPyPtr<TOtherPythonType>& InOther)
	{
		if (static_cast<const void*>(this) != static_cast<const void*>(&InOther))
		{
			TPythonType* NewPtr = InOther.Ptr;
			Py_XINCREF(NewPtr);
			TPythonType* OldPtr = Ptr;
			Ptr = NewPtr;
			Py_XDECREF(OldPtr);
		}
		return *this;
	}

	/** Move a pointer */
	TUPyPtr& operator=(TUPyPtr&& InOther)
	{
		if (this != &InOther)
		{
			TPythonType* OldPtr = Ptr;
			Ptr = InOther.Ptr;
			InOther.Ptr = nullptr;
			Py_XDECREF(OldPtr);
		}
		return *this;
	}

	/** Move a pointer */
	template <typename TOtherPythonType>
	TUPyPtr& operator=(TUPyPtr<TOtherPythonType>&& InOther)
	{
		if (static_cast<const void*>(this) != static_cast<const void*>(&InOther))
		{
			TPythonType* OldPtr = Ptr;
			Ptr = InOther.Ptr;
			InOther.Ptr = nullptr;
			Py_XDECREF(OldPtr);
		}
		return *this;
	}

	explicit operator bool() const
	{
		return Ptr != nullptr;
	}

	bool IsValid() const
	{
		return Ptr != nullptr;
	}

	operator TPythonType*() const
	{
		return Ptr;
	}

	TPythonType& operator*()
	{
		check(Ptr);
		return *Ptr;
	}

	const TPythonType& operator*() const
	{
		check(Ptr);
		return *Ptr;
	}

	TPythonType* operator->()
	{
		check(Ptr);
		return Ptr;
	}

	const TPythonType* operator->() const
	{
		check(Ptr);
		return Ptr;
	}

	TPythonType*& Get()
	{
		return Ptr;
	}

	TPythonType* GetPtr() const
	{
		return Ptr;
	}

	TPythonType* Release()
	{
		TPythonType* RetPtr = Ptr;
		Ptr = nullptr;
		return RetPtr;
	}

	void Reset()
	{
		TPythonType* OldPtr = Ptr;
		Ptr = nullptr;
		Py_XDECREF(OldPtr);
	}

private:
	TUPyPtr(TPythonType* InPtr, const bool bIncRef)
		: Ptr(InPtr)
	{
		if (bIncRef)
		{
			Py_XINCREF(Ptr);
		}
	}

	TPythonType* Ptr;
};

typedef TUPyPtr<PyObject> FUPyObjectPtr;
typedef TUPyPtr<PyTypeObject> FUPyTypeObjectPtr;

